<p align="center">
  <a href="architecture.ru.md"><kbd>Русский</kbd></a>
  <a href="architecture.en.md"><kbd>English</kbd></a>
  <a href="architecture.zh-CN.md"><kbd>中文（简体）</kbd></a>
  <a href="architecture.ja.md"><kbd><strong>日本語</strong> ✓</kbd></a>
  <a href="architecture.de.md"><kbd>Deutsch</kbd></a>
</p>

<p align="center">
  <a href="../../README.ja.md">← README</a> ·
  <a href="features.ja.md">機能</a> ·
  <a href="setup.ja.md">起動</a>
</p>

# アーキテクチャと同期

## 統合ワークフローの仕組み

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><img src="../assets/readme/remcard-workflow.ja.svg" width="100%" alt="医師、看護師、手術室が、共通のデータフォルダー、医療データベース、設定、バックアップを使用"></a>
</p>

RemCardは、共通のデータフォルダーを使用する<strong>PySide6</strong>製のデスクトップアプリケーションです。端末での通常業務に、別途Webサーバーは必要ありません。アプリケーションの階層構造は、<strong>インターフェース → サービス → DAO → SQLite</strong>です。

### ネットワーク接続時の医師・看護師の操作

1. <strong>保存。</strong> RemCardは、まず診療記録の変更指示を端末内の保護されたジャーナルに記録し、バックグラウンドで共有データベースに反映します。変更内容と指示IDを含む処理記録を同じトランザクションに書き込み、`COMMIT` の成功時に保存が確定します。
2. <strong>別の端末への反映。</strong> トリガーが同じトランザクション内で`change_log`に通知を記録します。`DataUpdateMonitor`が変更を検知し、`SyncCoordinator`が古いデータを無効化した後、端末が必要なスナップショットを再読み込みします。キャッシュファイルをコンピューター間で転送することはありません。
3. <strong>高速な読み取り。</strong> `ReadCoordinator`、スナップショット、ローカルキャッシュが表示を高速化します。最初のローカルレプリカはSQLite Backup APIで作成され、その後の小規模な変更は別のローカル候補コピーに適用されます。候補を検証してから既存コピーをアトミックに置き換えます。制限の超過や互換性の問題がある場合は完全コピーを行います。レプリカは読み取り専用です。必要なバージョンより古い場合は、読み取り先を中央データベースに切り替えます。臨床データの正本は、引き続き中央データベースで`COMMIT`された記録です。レプリカの更新に 3 回連続で失敗すると警告が表示されます。データベース使用中の通常の延期は回数に含まれません。
4. <strong>応答性。</strong> スナップショットの読み込み、ネットワーク経由の書き込み、分析、PDF処理にはバックグラウンドタスクを使用します。遅れて届いた結果は、現在開いている患者や選択期間に適用する前に確認されます。
5. <strong>復旧。</strong> 次回ログイン時に、未完了の指示と共有データベースの処理記録を照合します。保存後に応答が届かなかった場合でも、二重登録を防げます。[障害時の手順](../exit_recovery.md)（ロシア語）を参照してください。

[集中治療部門の緊急モード](../emergency_runbook.md)では、医師と看護師は専用のローカルデータベースで作業し、確認後にデータを転送します。[手術室](../operblock-local-first.md)では、常にその端末で手術記録を作成します。手術台を解放すると、終了した症例がバックグラウンドで共有アーカイブに送信されます。

### 実装の配置

| ディレクトリ | 役割 |
| --- | --- |
| [`ui/`](../../ui/) | 医師・看護師の業務画面、手術室、患者記録の各セクター、アーカイブ、処置、画面設定。 |
| [`services/`](../../services/) | アプリケーションの操作、計算、水分出納、栄養、読み取りと同期の調整。 |
| [`services/analytics/`](../../services/analytics/) | 指標レジストリ、データ抽出、コホート、比較、統計、グラフ用データ。 |
| [`data/`](../../data/) | DAO、モデル、マスターデータ、独立した設定データベース。 |
| [`app/`](../../app/) | 起動と役割、パス、SQLite基盤、レプリカ、バックアップ、緊急モード、ログ、更新。 |
| [`scripts/`](../../scripts/)、[`tests/`](../../tests/) | ビルドと配布、CI、品質チェック、自動テスト、安全性シナリオ。 |

詳細な[正本と同期の契約](../source_of_truth_and_sync_contract.md)では、トランザクションの境界、レプリカの鮮度、キャッシュの規則を説明しています。

## インタラクティブなアーキテクチャマップ

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><strong>RemCardのインタラクティブマップを開く →</strong></a><br>
  <sub>主要モジュール26個 · 確認済みの関連54本 · 横断的な処理フロー8本</sub>
</p>

フローを選ぶと、医師の指示の保存、看護師の実施記録、障害後の照合を追跡できます。別の端末への反映や終了した手術症例の転送も確認できます。2026年9月23日時点のマップに、バージョン5.3.2のコードに基づく更新を加えました。モジュールをクリックすると、関連するモジュール、ソースファイル、テストが表示されます。

マップはすべてブラウザー内で動作し、外部サーバーへデータを送信しません。検証可能な元データは[`codemap.json`](../codemap/codemap.json)、単体で動作するHTML版は[`codemap.html`](../codemap/codemap.html)で確認できます。
