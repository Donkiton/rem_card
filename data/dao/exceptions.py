from rem_card.services.concurrency import DataConflictError


class OptimisticLockError(DataConflictError):
    """Исключение, выбрасываемое при конфликте версий (Optimistic Locking)."""
