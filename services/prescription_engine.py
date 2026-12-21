import copy
import os
import re
import threading
import time
from collections.abc import Mapping
from typing import Dict, Any, Tuple, List, Optional
from datetime import datetime, timedelta

from rem_card.services.settings.settings_service import (
    DRUG_CATALOG_KEY,
    ORDER_TEMPLATES_KEY,
    get_settings_service,
)

TEMPLATE_ORDER_KEY = "template_order"


class PrescriptionCatalogUnavailable(RuntimeError):
    """The managed runtime has not published a prescription catalog yet."""


def _float_env(name: str, default: float, *, minimum: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = float(default)
    return max(minimum, value)


class PrescriptionEngine:
    _DATASETS = (
        ("drugs", "drugs"),
        ("groups", "groups"),
        ("dilutions", "diluents"),
        ("templates", "templates"),
        ("forms", "forms"),
        ("admin_types", "admin_types"),
    )

    def __init__(self):
        # Храним данные в памяти
        self._lock = threading.RLock()
        self._last_loaded_signature = None
        self._catalog_available = False
        # A global engine survives a settings-service reconfiguration.  Keep
        # the source identity next to the signature so a new database can
        # never inherit the previous database's catalog while its cache is
        # still warming up.
        self._catalog_source_token = None
        self._managed_runtime = False
        self.drugs = {}
        self.groups = {}
        self.dilutions = {}
        self.templates = {}
        self.forms = {}
        self.admin_types = {}
        self._signature_check_interval_sec = _float_env(
            "REMCARD_PRESCRIPTION_SETTINGS_CHECK_SEC",
            2.0,
            minimum=0.0,
        )
        self._last_signature_check_mono = 0.0
        # The managed normal runtime must never synchronously read the central
        # settings DB while this global module is imported.  Legacy/fake
        # services intentionally retain the historical eager behavior.
        self._initialize_catalog()

    def _runtime_snapshot(self):
        """Return the settings service and its non-blocking cache identity."""
        service = get_settings_service()
        # ``startup_cache`` is the explicit mode boundary.  A service without
        # an active cache is a legacy/direct API path and keeps synchronous
        # compatibility; managed normal runtimes expose a cache manager even
        # while it is still pending.
        cache = getattr(service, "startup_cache", None)
        return service, cache is not None, (service, cache)

    def _sync_runtime_source(self, managed: bool, source_token) -> None:
        with self._lock:
            if source_token == getattr(self, "_catalog_source_token", None):
                self._managed_runtime = managed
                return
            # Do not let a catalog from another normal DB, emergency session,
            # or offline mode remain visible while the new source is
            # unavailable.
            self._catalog_source_token = source_token
            self._managed_runtime = managed
            self._last_loaded_signature = None
            self._catalog_available = False
            self.__dict__.update({name: {} for name, _ in self._DATASETS})

    @staticmethod
    def _valid_cached_payload(result):
        if not isinstance(result, tuple) or len(result) != 2:
            return None
        signature, loaded = result
        if signature is None or not isinstance(loaded, Mapping):
            return None
        for value in loaded.values():
            if value is not None and not isinstance(value, Mapping):
                return None
        return signature, loaded

    def _read_cached_datasets(self):
        """Read the startup cache without opening or touching SQLite."""
        with self._lock:
            service, managed, source_token = self._runtime_snapshot()
            self._sync_runtime_source(managed, source_token)
            if not managed:
                return False, None, source_token
            return True, self._valid_cached_payload(service.cached_prescription_datasets()), source_token

    def _apply_loaded(self, signature, loaded, *, source_token=None) -> bool:
        if not isinstance(loaded, Mapping):
            return False
        # StartupSettingsCache exposes an immutable-to-callers snapshot.  A
        # single deep copy at publication keeps the legacy direct dictionaries
        # mutable without sharing nested payloads with the cache.
        normalized = dict(loaded)
        if "dilutions" not in normalized and "diluents" in normalized:
            normalized["dilutions"] = normalized["diluents"]
        with self._lock:
            if source_token is not None:
                service, managed, current_source = self._runtime_snapshot()
                if not managed or source_token != current_source or source_token != self._catalog_source_token:
                    return False
                current = service.cached_prescription_datasets()
                if current is None or current[0] != signature:
                    return False
            datasets = {
                name: copy.deepcopy(dict(normalized[name])) if isinstance(normalized.get(name), Mapping) else {}
                for name, _ in self._DATASETS
            }
            self.__dict__.update(datasets, _last_loaded_signature=signature, _catalog_available=True)
        return True

    def _initialize_catalog(self) -> None:
        managed, cached, source_token = self._read_cached_datasets()
        if managed:
            if cached:
                signature, loaded = cached
                self._apply_loaded(signature, loaded, source_token=source_token)
            return
        self.reload(force=True)

    @property
    def catalog_available(self) -> bool:
        return bool(getattr(self, "_catalog_available", False))

    @property
    def catalog_loading(self) -> bool:
        return bool(getattr(self, "_managed_runtime", False) and not self.catalog_available)

    @property
    def catalog_managed(self) -> bool:
        return bool(getattr(self, "_managed_runtime", False))

    @property
    def catalog_status(self) -> str:
        """Non-blocking readiness state for user-facing loading hints."""
        if not getattr(self, "_managed_runtime", False):
            return "ready" if self.catalog_available else "legacy"
        try:
            service, managed, _source_token = self._runtime_snapshot()
            if not managed:
                return "ready" if self.catalog_available else "legacy"
            cache = getattr(service, "startup_cache", None)
            status = str(getattr(cache, "status", "pending") or "pending").lower()
        except Exception:
            status = "pending"
        if self.catalog_available and status == "unverified":
            return "stale"
        if self.catalog_available:
            return "ready"
        return status if status in {"pending", "unverified"} else "pending"

    def managed_catalog_revision(self):
        service, managed, source_token = self._runtime_snapshot()
        if not managed:
            return None
        cached = service.cached_prescription_datasets()
        return source_token, cached[0] if cached else None

    def displayed_catalog_revision(self):
        with self._lock:
            if self._managed_runtime:
                return self._catalog_source_token, self._last_loaded_signature
            return None

    def ensure_catalog_ready(self, *, sync_legacy: bool = True, force_check: bool = False) -> bool:
        """Make the in-memory catalog usable without blocking managed UI."""
        managed, cached, source_token = self._read_cached_datasets()
        if managed:
            if cached:
                signature, loaded = cached
                if signature != self._last_loaded_signature or not self.catalog_available:
                    self._apply_loaded(signature, loaded, source_token=source_token)
            return self.catalog_available
        if not sync_legacy:
            return self.catalog_available
        self.reload_if_changed(force_check=force_check)
        return self.catalog_available

    def reload(self, *, force: bool = True) -> bool:
        """Перезагрузка всех данных (сначала seed, потом накатываем overrides)"""
        managed, cached, source_token = self._read_cached_datasets()
        if managed:
            if not cached:
                return False
            signature, loaded = cached
            if not force and signature == self._last_loaded_signature:
                return False
            return self._apply_loaded(signature, loaded, source_token=source_token)
        with self._lock:
            self._last_signature_check_mono = time.monotonic()
            return self._reload_locked(force=force)

    def reload_if_changed(self, *, force_check: bool = False) -> bool:
        """Проверяет версии settings DB и перезагружает справочники, если они изменились."""
        managed, cached, source_token = self._read_cached_datasets()
        if managed:
            with self._lock:
                if not force_check and self._last_loaded_signature is not None:
                    now_mono = time.monotonic()
                    if (now_mono - self._last_signature_check_mono) < self._signature_check_interval_sec:
                        return False
                self._last_signature_check_mono = time.monotonic()
                if not cached:
                    return False
                signature, loaded = cached
                if signature == self._last_loaded_signature and self._catalog_available:
                    return False
            return self._apply_loaded(signature, loaded, source_token=source_token)
        with self._lock:
            if not force_check and self._last_loaded_signature is not None:
                now_mono = time.monotonic()
                if (now_mono - self._last_signature_check_mono) < self._signature_check_interval_sec:
                    return False
            self._last_signature_check_mono = time.monotonic()
            try:
                return self._reload_locked(force=False)
            except Exception:
                if self._last_loaded_signature is None:
                    raise
                return False

    def prepare_reload_if_changed(self, *, force_check: bool = False):
        """Read settings off the UI thread and return an atomic apply payload.

        The caller must invoke :meth:`apply_prepared_reload` in its receiving
        thread.  This keeps readers of the in-memory dictionaries from seeing
        a partially replaced catalog while a network settings read is running.
        """
        service, managed, source_token = self._runtime_snapshot()
        with self._lock:
            baseline_source = self._catalog_source_token
            baseline_signature = self._last_loaded_signature
            now = time.monotonic()
            if (source_token == baseline_source and not force_check and baseline_signature is not None
                    and now - self._last_signature_check_mono < self._signature_check_interval_sec):
                return None
            self._last_signature_check_mono = now

        if managed:
            cached = self._valid_cached_payload(service.cached_prescription_datasets())
            if cached is None:
                return None
            signature, loaded = cached
        else:
            signature = self._current_signature(service)
            if source_token == baseline_source and signature == baseline_signature and not force_check:
                return None
            loaded = service.load_prescription_datasets()
        if source_token == baseline_source and signature == baseline_signature and not force_check:
            return None
        return {
            "baseline_source": baseline_source,
            "baseline_signature": baseline_signature,
            "source_token": source_token,
            "signature": signature,
            "loaded": loaded,
        }

    def apply_prepared_reload(self, prepared) -> bool:
        """Apply a catalog read prepared by ``prepare_reload_if_changed``."""
        if not prepared or not self._lock.acquire(blocking=False):
            return False
        try:
            service, managed, current_source = self._runtime_snapshot()
            if (prepared["source_token"] != current_source
                    or prepared["baseline_source"] != self._catalog_source_token
                    or prepared["baseline_signature"] != self._last_loaded_signature):
                return False
            if managed:
                cached = service.cached_prescription_datasets()
                if cached is None or cached[0] != prepared["signature"]:
                    return False
            self._sync_runtime_source(managed, current_source)
            token = current_source if managed else None
            return self._apply_loaded(prepared["signature"], prepared["loaded"], source_token=token)
        finally:
            self._lock.release()

    def _reload_locked(self, *, force: bool) -> bool:
        signature = self._current_signature()
        if not force and signature == self._last_loaded_signature:
            return False

        return self._apply_loaded(signature, self._load_all())

    def _current_signature(self, service=None):
        service = service if service is not None else get_settings_service()
        return (
            service.get_catalog_version(DRUG_CATALOG_KEY),
            service.get_catalog_version(ORDER_TEMPLATES_KEY),
        )

    def _load_all(self) -> Dict[str, Dict[str, Any]]:
        return get_settings_service().load_prescription_datasets()

    def _ordered_templates(self, templates: Dict[str, Any], order_keys: Any = None) -> Dict[str, Any]:
        if isinstance(order_keys, list):
            ordered = {}
            seen = set()
            for key in order_keys:
                if key in templates and key not in seen:
                    ordered[key] = templates[key]
                    seen.add(key)
            for key, data in templates.items():
                if key not in seen:
                    ordered[key] = data
            return ordered

        return dict(sorted(templates.items(), key=lambda x: x[1].get("name", x[0])))

    def ordered_templates_items(self) -> List[Tuple[str, Dict[str, Any]]]:
        self.reload_if_changed()
        return list(self.templates.items())

    def _load_merged(self, name: str) -> Dict[str, Any]:
        """Возвращает справочник из центральной settings DB."""
        if getattr(self, "_managed_runtime", False):
            self.ensure_catalog_ready(sync_legacy=False)
            attr_name = {
                "diluents": "dilutions",
            }.get(name, name)
            return dict(getattr(self, attr_name, {}) or {})
        with self._lock:
            loaded = get_settings_service().load_prescription_datasets()
            attr_name = {
                "diluents": "dilutions",
            }.get(name, name)
            return dict(loaded.get(attr_name, {}))

    def _save_override(self, name: str, key: str, data: Dict[str, Any]):
        """Сохраняет правки в settings DB."""
        with self._lock:
            self._save_override_locked(name, key, data)

    def _save_override_locked(self, name: str, key: str, data: Dict[str, Any]):
        get_settings_service().save_prescription_item(name, key, dict(data or {}))
        self._last_loaded_signature = None
        self._last_signature_check_mono = 0.0

    def _delete_override(self, name: str, key: str):
        """
        Скрывает элемент справочника в settings DB.
        """
        with self._lock:
            self._delete_override_locked(name, key)

    def _delete_override_locked(self, name: str, key: str):
        get_settings_service().delete_prescription_item(name, key)
        self._last_loaded_signature = None
        self._last_signature_check_mono = 0.0

    def _save_and_update(self, attr_name: str, dict_name: str, key: str, data: Dict[str, Any]):
        with self._lock:
            self._save_override_locked(dict_name, key, data)
            self._refresh_after_catalog_write_locked()

    def _delete_and_reload(self, dict_name: str, key: str):
        with self._lock:
            self._delete_override_locked(dict_name, key)
            self._refresh_after_catalog_write_locked()

    def save_template_order(self, order_keys: List[str]):
        """Сохраняет пользовательский порядок клинических протоколов."""
        with self._lock:
            valid_order = []
            seen = set()
            for key in order_keys:
                if key in self.templates and key not in seen:
                    valid_order.append(key)
                    seen.add(key)
            for key in self.templates:
                if key not in seen:
                    valid_order.append(key)
                    seen.add(key)

            service = get_settings_service()
            service.save_template_order(valid_order)
            if getattr(service, "startup_cache", None) is not None:
                self._refresh_after_catalog_write_locked()
            else:
                self.templates = self._ordered_templates(self.templates, valid_order)
                self._last_loaded_signature = None
                self._last_signature_check_mono = 0.0

    def _refresh_after_catalog_write_locked(self):
        service, managed, _token = self._runtime_snapshot()
        if managed:
            # Administration already performs an explicit network write. Make
            # its new version visible through the same coherent cache readers use.
            if service.startup_cache.refresh():
                self.reload(force=True)
        else:
            self._reload_locked(force=True)

    # --- CRUD operations for Admin Panel ---
    
    def save_custom_drug(self, key: str, data: Dict[str, Any]):
        self._save_and_update("drugs", "drugs", key, data)

    def save_custom_drugs(self, items: List[Tuple[str, Dict[str, Any]]]):
        with self._lock:
            for key, data in items:
                self._save_override_locked("drugs", key, data)
            self._refresh_after_catalog_write_locked()
        
    def delete_custom_drug(self, key: str):
        self._delete_and_reload("drugs", key)

    def save_custom_group(self, key: str, data: Dict[str, Any]):
        self._save_and_update("groups", "groups", key, data)

    def delete_custom_group(self, key: str):
        self._delete_and_reload("groups", key)

    def save_custom_dilution(self, key: str, data: Dict[str, Any]):
        self._save_and_update("dilutions", "diluents", key, data)
        
    def delete_custom_dilution(self, key: str):
        self._delete_and_reload("diluents", key)
        
    def save_custom_template(self, key: str, data: Dict[str, Any]):
        self._save_and_update("templates", "templates", key, data)

    def save_custom_templates(self, items: List[Tuple[str, Dict[str, Any]]]):
        with self._lock:
            for key, data in items:
                self._save_override_locked("templates", key, data)
            self._refresh_after_catalog_write_locked()
        
    def delete_custom_template(self, key: str):
        self._delete_and_reload("templates", key)

    def save_custom_form(self, key: str, data: Dict[str, Any]):
        self._save_and_update("forms", "forms", key, data)
        
    def delete_custom_form(self, key: str):
        self._delete_and_reload("forms", key)

    def save_custom_admin_type(self, key: str, data: Dict[str, Any]):
        self._save_and_update("admin_types", "admin_types", key, data)
        
    def delete_custom_admin_type(self, key: str):
        self._delete_and_reload("admin_types", key)

    # --- Core Search Logic ---

    def normalize(self, text: str) -> str:
        return text.lower().replace(",", ".").strip()

    def is_inhalation_route(self, route: str) -> bool:
        """В назначениях сохраняется название пути, в справочнике — его код."""
        value = str(route or "").strip().casefold()
        name = self.admin_types.get("spray", {}).get("name_ru")
        return bool(value) and value in ("ингаляционно", "spray", str(name or "").strip().casefold())

    def detect_star_drug(self, text: str) -> Tuple[Optional[str], Optional[Dict]]:
        """Ищет препарат по star_alias (быстрый ввод)"""
        self.reload_if_changed()
        text = self.normalize(text)
        for key, data in self.drugs.items():
            star = data.get("star_alias", "").replace("*", "") # Убираем звездочку для сравнения
            if not star: continue
            
            # Если ввод начинается с этого алиаса (например, ввод "омез 20" начинается с "омез")
            if text.startswith(star):
                return key, data
        return None, None

    def detect_drug(self, text: str, *, refresh: bool = True) -> Tuple[Optional[str], Optional[Dict]]:
        """Ищет препарат; расчёты GUI используют уже загруженный каталог."""
        if refresh:
            self.reload_if_changed()
        # Keep one published dictionary for the entire lookup.  In particular,
        # refresh=False neither reads settings nor waits for a network reload's
        # lock; the view prepares catalog updates in its background worker.
        drugs = self.drugs
        text = self.normalize(text)
        # Разбиваем на слова для более точного поиска
        tokens = text.split()
        if not tokens: return None, None
        
        first_token = tokens[0]
        
        # 1. Сначала проверяем точное совпадение ключа (case-insensitive)
        for key, data in drugs.items():
            if key.lower() == first_token:
                return key, data

        # 2. Проверяем латынь и алиасы
        for key, data in drugs.items():
            if data.get("latin", "").lower() == first_token:
                return key, data
                
            for alias in data.get("aliases", []):
                if self.normalize(alias) == first_token:
                    return key, data
                    
        # 3. Частичное совпадение (если ввели часть названия)
        for key, data in drugs.items():
            if first_token in key.lower() or first_token in data.get("latin", "").lower():
                return key, data
            for alias in data.get("aliases", []):
                if first_token in self.normalize(alias):
                    return key, data
                    
        return None, None

    def parse_dose(self, text: str) -> Optional[float]:
        match = re.search(r"(\d+(\.\d+)?)", text)
        if not match:
            return None
        return float(match.group(1))

    @staticmethod
    def component_dose_is_positive(value: Any) -> bool:
        try:
            return float(value) > 0
        except (TypeError, ValueError):
            return False

    def build_full_prescription(self, drug_key: str, data: Dict[str, Any]):
        """Формирует строку на основе данных из DrugAssignmentDialog"""
        if not self.ensure_catalog_ready():
            raise PrescriptionCatalogUnavailable("Справочники назначений ещё загружаются")
        drug = self.drugs.get(drug_key, {})
        latin = drug.get("latin", drug_key)
        
        dose = data.get("dose", 0)
        unit = data.get("unit", "mg")
        admin_type = data.get("admin_type", "bolus")
        duration = data.get("duration_min", 0)
        dilution = data.get("dilution")
        
        # Определяем префикс из формы
        form_key = data.get("form_key", drug.get("form_key"))
        form_info = self.forms.get(form_key, {})
        prefix = form_info.get("latin_abbr", "").strip()
        
        if prefix:
            if not prefix.endswith("."):
                prefix += "."
            res = f"{prefix} {latin} {dose:g} {unit}"
        else:
            res = f"{latin} {dose:g} {unit}"
        
        # Разведение
        # Растворитель для обычного добавления (аналогично ручному, идет через +)
        # Это распарсится в OrderInputHandler и попадет в comment
        can_dilute = form_info.get("can_dilute", True)
        if dilution and can_dilute:
            dil_base = dilution.get("base")
            dil_vol = dilution.get("volume", 0)
            dil_info = self.dilutions.get(dil_base, {})
            dil_display = dil_info.get("display", dil_base)
            res += f" + S. {dil_display} - {dil_vol} ml"
            
        # Способ введения (через тег)
        admin_type_info = self.admin_types.get(admin_type, {})
        admin_type_name = admin_type_info.get("name_ru", admin_type)
        if admin_type_name:
            res += f" [ROUTE:{admin_type_name.lower()}]"
        
        # Длительность (через тег). Для форм без длительности явно пишем 0,
        # чтобы парсер не подставил дефолт из карточки препарата.
        can_dilute = form_info.get("can_dilute", True)
        if can_dilute:
            if duration == -1:
                res += " [DUR:-1]"
            else:
                # Всегда добавляем тег, даже если 0, чтобы перебить дефолт из базы
                res += f" [DUR:{duration}]"
        else:
            res += " [DUR:0]"
            
        return res

    def build_prescription(self, text: str, dilution_choice: Optional[Dict] = None):
        """Формирует строку назначения для одиночного ввода"""
        if not self.ensure_catalog_ready():
            return {
                "loading": True,
                "error": "Справочники назначений ещё загружаются",
            }
        # Сначала ищем препарат в исходном тексте с пробелами
        # Это важно, так как нормализация может склеить название и дозу "ceftriaxone1.0"
        
        # 1. Поиск препарата (сначала по звездочке, потом обычный)
        drug_key, drug = self.detect_star_drug(text)
        if not drug:
            drug_key, drug = self.detect_drug(text)
            
        if not drug:
            return {"error": f"Препарат не найден (ввод: {text})"}
            
        # Теперь можно нормализовать текст для парсинга дозы
        text = self.normalize(text)

        # 2. Парсим дозу
        dose = self.parse_dose(text)
        if dose is None:
            dose = drug.get("default_dose", 0)

        unit = drug.get("unit", "mg")
        latin = drug.get("latin", drug_key)
        admin_type = drug.get("admin_type", "bolus")
        
        # Проверяем форму на необходимость разведения
        form_key = drug.get("form_key")
        form_info = self.forms.get(form_key, {})
        can_dilute = form_info.get("can_dilute", True)

        # 3. Базовая часть (Префикс)
        # Берем префикс из формы
        prefix = form_info.get("latin_abbr", "").strip()
        if prefix:
            if not prefix.endswith("."):
                prefix += "."
                
        if drug.get("is_multicomp"):
            # Строим строку из компонентов
            comp_strs = []
            for comp in drug.get("components", []):
                c_key = comp.get("drug_key")
                c_dose = comp.get("default_dose", 0)
                if not self.component_dose_is_positive(c_dose):
                    continue
                c_drug = self.drugs.get(c_key, {})
                c_lat = c_drug.get("latin", c_key)
                c_unit = c_drug.get("unit", "")
                
                # Используем общий префикс, так как форма задана для всего препарата
                c_str = f"{prefix} {c_lat} - {c_dose:g} {c_unit}" if prefix else f"{c_lat} - {c_dose:g} {c_unit}"
                comp_strs.append(c_str)
            if not comp_strs:
                return {"error": "Не указана дозировка компонентов многокомпонентного препарата"}
            base_presc = " + ".join(comp_strs)
        else:
            if prefix:
                base_presc = f"{prefix} {latin} {dose:g} {unit}"
            else:
                base_presc = f"{latin} {dose:g} {unit}"

        # 4. Логика разведения
        if can_dilute and admin_type in ["infusion", "continuous"]:
            if not dilution_choice:
                # Если у препарата есть дефолтное разведение, предлагаем его
                return {
                    "stage": "choose_dilution",
                    "base": base_presc,
                    "default_dilution": drug.get("default_dilution"),
                }
            
            # Применяем выбор разведения
            dil_base = dilution_choice.get("base")
            dil_vol = dilution_choice.get("volume", 0)
            dil_info = self.dilutions.get(dil_base, {})
            dil_display = dil_info.get("display", dil_base)
            
            res = f"{base_presc} + S. {dil_display} - {dil_vol} ml"
            return {"result": res}
            
        return {"result": base_presc}

    # --- Scheduling & Conflicts Logic ---
    
    def generate_schedule(self, template: Dict, start_time: datetime) -> List[Dict]:
        """Генерирует расписание по шаблону от времени start_time"""
        if not self.ensure_catalog_ready():
            return []
        result = []
        
        for d in template.get("drugs", []):
            drug_key = d.get("drug")
            drug_info = self.drugs.get(drug_key, {})
            group_key = drug_info.get("group")
            group_info = self.groups.get(group_key, {})
            
            freq = d.get("freq", 1)
            shift = group_info.get("offset_min", 0)
            duration_min = drug_info.get("duration_min", 0)
            
            # Для continuous игнорируем freq, ставим 1 блок на сутки
            admin_type = drug_info.get("admin_type", "bolus")
            if admin_type == "continuous":
                freq = 1
                duration_min = 1440 # 24 часа
                
            interval = 24 // freq if freq > 0 else 24
            base_time = start_time + timedelta(minutes=shift)

            for i in range(freq):
                t = base_time + timedelta(hours=i * interval)

                item = {
                    "drug_key": drug_key,
                    "drug_latin": drug_info.get("latin", drug_key),
                    "dose": d.get("dose", drug_info.get("default_dose", 0)),
                    "unit": drug_info.get("unit", "mg"),
                    "time": t,
                    "duration_min": duration_min,
                    "admin_type": admin_type,
                    "uses_line": drug_info.get("uses_line", False),
                    "color": group_info.get("color", "#bdc3c7"),
                    "group_name": group_info.get("name_ru", "")
                }
                
                # Если требует разведения
                if "diluent" in d:
                    dil_key = d["diluent"].get("base")
                    dil_vol = d["diluent"].get("volume", 0)
                    if dil_key in self.dilutions:
                        item["diluent_short"] = self.dilutions[dil_key].get("short", "S.")
                        item["diluent_display"] = self.dilutions[dil_key].get("display", dil_key)
                        item["diluent_volume"] = dil_vol
                            
                result.append(item)

        return sorted(result, key=lambda x: x["time"])

    def check_conflicts(self, schedule: List[Dict], lines_total: int = 2) -> List[Tuple[Dict, Dict]]:
        """Проверяет превышение допустимого количества линий в любой момент времени"""
        conflicts = []
        
        # Собираем все точки изменения состояния (start и end) для событий, занимающих линию
        events = []
        for i, item in enumerate(schedule):
            if not item.get("uses_line"):
                continue
                
            start = item["time"]
            duration = item.get("duration_min", 0)
            # Если это continuous (дозатор), считаем, что он занимает линию "навсегда" в рамках суток
            end = start + timedelta(minutes=duration) if duration > 0 else start + timedelta(hours=24)
            
            events.append((start, 1, i)) # 1 = линия занята
            events.append((end, -1, i))  # -1 = линия освобождена
            
        # Сортируем события по времени
        events.sort(key=lambda x: x[0])
        
        active_items = set()
        for _event_time, diff, item_idx in events:
            if diff == 1:
                active_items.add(item_idx)
            else:
                active_items.discard(item_idx)
                
            if len(active_items) > lines_total:
                # Нашли пересечение, превышающее лимит портов
                # Выдаем первые два из активных как пример конфликта
                active_list = list(active_items)
                conflicts.append((schedule[active_list[0]], schedule[active_list[1]]))
                
        # Удаляем дубликаты конфликтов
        unique_conflicts = []
        seen = set()
        for a, b in conflicts:
            pair_id = tuple(sorted([a["drug_key"], b["drug_key"]]))
            if pair_id not in seen:
                seen.add(pair_id)
                unique_conflicts.append((a, b))

        return unique_conflicts

# Global instance
engine = PrescriptionEngine()
