# アニメ総合ランキング・トラッカー

主要動画配信サービス（総合ランキング）および海外アニメランキングを毎日自動取得し、GitHub Pages で公開するためのリポジトリです。

## セットアップ手順
1. GitHub で Public リポジトリを作成し、このフォルダ内のファイルをアップロードします。
2. **Actions** タブから `Build Works Master Dictionary` を手動実行し、対象クールの `data/works_master.json` を生成します。
3. **Actions** タブから `Daily Anime Ranking Update` を手動実行し、`data/latest.json` が生成されることを確認します。
4. **Settings → Pages** で `Branch: main` / `/ (root)` を設定して保存します。
