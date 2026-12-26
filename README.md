# BaoGe Music Bot

A production-grade, high-fidelity Discord music bot built for studio-grade audio quality, multi-platform streaming, and intelligent autoplay.

Official Site: [https://musicbot.bybaoge.com](https://musicbot.bybaoge.com)
Discord Community: [https://discord.gg/92BB9zGRmS](https://discord.gg/92BB9zGRmS)
License: AGPL-3.0

---

## Language Navigation / 語言導覽 / 语言导航 / 言語ナビゲーション

* [English](#english)
* [繁體中文](#繁體中文)
* [简体中文](#简体中文)
* [日本語](#日本語)

---

<a id="english"></a>
## English

### Overview
BaoGe Music Bot is a self-hosted Discord music bot engineered for stability, multi-platform support, dynamic DSP filtering, and studio audio purity.

### Key Features
* Hybrid Audio Architecture (v3.3.0): Runs on Lavalink 4.2+ (DAVE E2EE voice, pure Opus streaming, 15-band instant DSP EQ, 0ms pre-resolved track transitions, Active-Standby multi-node HA) paired with an internal HTTP AudioBridge (with `YT_PROXY` HTTP/SOCKS5 relay) for custom-header/HLS/proxied streams and automatic standalone FFmpeg fallback.
* Multi-Instance & Free DJ Controls: Native & Docker multi-bot support (`Bot 2` via `.env.bot2` sharing Lavalink/PoToken), free `/djrole` permission management, and hot-restart state recovery.
* Automated YouTube PoToken & VPS Defense: Built-in `bgutil-ytdlp-pot-provider` integration in `start_native.bat` and `docker-compose.yml`, bundled Deno JS runtime in Docker for EJS/cookies, and optional `YT_PROXY` routing for datacenter/VPS IPs.
* Multi-Platform Support: YouTube, YouTube Music, Bilibili, StreetVoice (HLS direct extraction), KKBOX (Widget & API parsing), Spotify (ISRC + scraper), Apple Music, SoundCloud.
* Audio Purity Filter: Two-tier track matching (`track_name`/`artist_name`/`isrc` + CJK Simplified/Traditional normalization) that excludes live covers and off-duration edits.
* Smart Autoplay: Automatically transitions into official radio recommendations when the queue ends.
* Dynamic DSP Equalizer & Lyrics: Real-time 15-band EQ presets (Flat, Bass Boost, Vocal Boost, Treble Boost), instant seeking, and `/lyrics` lookup (plus panel Lyrics button).
* Internationalization (i18n): Automatic guild language detection and persisted manual switching via `/language` or `/lg` (en_US, zh_TW, zh_CN, ja_JP).
* Interactive Control Panel: In-message real-time progress bar, volume controls, lyrics button, and playback management controls.

### Quick Start (Native Windows or Docker)
* **Native Windows**: Place `Lavalink.jar` (v4.2+) in `lavalink/`, copy `.env.example` to `.env` & `lavalink/application.example.yml` to `lavalink/application.yml`, and run `start_native.bat`.
* **Docker**:
1. Clone the repository:
   git clone https://github.com/baooooge/baoge-music.git
   cd baoge-music

2. Configure environment & Lavalink:
   cp .env.example .env
   cp lavalink/application.example.yml lavalink/application.yml
   (Edit .env and enter your DISCORD_TOKEN)
   (All platform API keys such as SPOTIFY_*, YOUTUBE_API_KEY, and KKBOX_* are optional — leave them blank to use built-in fallbacks)

3. Run the container:
   docker compose up -d --build

### Command Reference
* `/play <search>`: Stream audio from title or supported URL.
* `/lyrics [query] [artist]`: Fetch synchronized/plain lyrics for the current track or a query.
* `/language` (`/lg`): Change server interface language.
* `/nowplaying` (`/np`): Display live playback progress bar, refresh button, and track information.
* `/queue`: View paginated playback queue.
* `/top [scope]`: View monthly or all-time top music charts.
* `/seek <timestamp>`: Seek playback position (e.g. `1:30` or `90`).
* `/equalizer`: Select real-time DSP equalizer presets (slight delay on switch).
* `/previous`: Return to the previous track in history.
* `/pause`: Pause current playback.
* `/resume`: Resume paused playback.
* `/skip`: Skip current track (supports vote skip and administrator override).
* `/skipto <index>`: Jump directly to a specific track in the queue.
* `/remove <index>`: Remove a specific track from the queue.
* `/clear`: Clear all queued tracks.
* `/loop`: Toggle between off, single-track loop, and queue loop.
* `/shuffle`: Randomize current queue order.
* `/autoleave`: Toggle automatic disconnect when voice channel is empty (24/7 mode toggle).
* `/volume <1-200>`: Adjust playback volume percentage.
* `/stop`: Clear queue, stop playback, and disconnect.

### License & Attribution
Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0).
* Original Author: BaoGe
* Website: https://musicbot.bybaoge.com
* Community: https://discord.gg/92BB9zGRmS
Under AGPL-3.0 Section 7, all distributions, forks, and deployments must retain the original author credits, website links, and community links.

[Back to Top](#language-navigation--語言導覽--语言导航--言語ナビゲーション)

---

<a id="繁體中文"></a>
## 繁體中文

### 專案簡介
BaoGe Music Bot 是一款專為錄音室級高保真音質設計的 Discord 音樂機器人，具備全平台解析、原音純化演算法與動態控制面板。

### 核心功能
* 混合高音質引擎 (v3.3.0)：以原生 Lavalink 4.2+（支援 Discord DAVE E2EE 語音、純 Opus 直通串流、15 段即時硬體 DSP EQ、背景預解析秒切與 Active-Standby 多節點 HA 備援）為核心，搭配內部 HTTP `AudioBridge`（內建 `YT_PROXY` HTTP/SOCKS5 中繼）支援街聲、B 站與代理串流，並保留獨立 FFmpeg 自動備援。
* 雙機分流與免費 DJ 控制：原生與 Docker 雙機器人分流架構（透過 `.env.bot2` 共享 Lavalink / PoToken 與狀態回復），免費開放 `/djrole` 權限控管與熱重啟無縫接續。
* 自動化 YouTube PoToken 與 VPS 防風控：`start_native.bat` 與 `docker-compose.yml` 內建 `bgutil-ytdlp-pot-provider`，Docker 內建 Deno JS Runtime（支援 EJS 與 Cookies），並提供 `YT_PROXY` 讓 VPS 可僅針對 YouTube 走乾淨代理出口。
* 全平台音訊支援：原生支援 YouTube、YouTube Music、Bilibili、StreetVoice（街聲 HLS 直鏈）、KKBOX、Spotify（ISRC + 結構化匹配）、Apple Music 與 SoundCloud。
* 智慧曲目純化與繁簡同義匹配：結合 `track_name` / `artist_name` / `isrc` 結構化評分與繁簡中文正規化，排除非官方翻唱與版本誤差。
* 智慧電台續播：播放清單播畢後，自動銜接官方廣播推薦曲目，音樂不中斷。
* 動態 DSP 等化器與即時歌詞：即時套用 15 段等化器（原音、重低音、人聲清晰、通透高音）、毫秒級進度跳轉，以及 `/lyrics` 指令與面板「歌詞」按鈕。
* 多國語言架構：自動偵測伺服器語系，並支援 `/language` 或 `/lg` 持久化切換（繁中、簡中、英文、日文）。
* 視覺化控制面板：點歌自動更新動態進度條、歌詞與全功能按鈕操控介面。

### 快速部署（原生 Windows 或 Docker）
* **原生 Windows**：將 `Lavalink.jar`（v4.2+）放入 `lavalink/`，複製 `.env.example` 為 `.env` 與 `lavalink/application.example.yml` 為 `lavalink/application.yml`，雙擊 `start_native.bat` 即可同時啟動 Lavalink 與機器人。
* **Docker**：
1. 下載專案原始碼：
   git clone https://github.com/baooooge/baoge-music.git
   cd baoge-music

2. 設定環境變數與 Lavalink：
   cp .env.example .env
   cp lavalink/application.example.yml lavalink/application.yml
   (編輯 .env 並填入 DISCORD_TOKEN)
   (Spotify、YouTube Data API v3、KKBOX 等平台 API 金鑰皆為選填，不一定要填，留空也會自動使用內建解析)

3. 啟動服務：
   docker compose up -d --build

### 指令清單
* `/play <歌名/網址>`：播放指定歌曲或平台播放清單。
* `/lyrics [歌名] [歌手]`：查詢目前播放歌曲或指定曲目的歌詞。
* `/language` (`/lg`)：設定伺服器介面語言。
* `/nowplaying` (`/np`)：查看當前即時播放進度條（附刷新按鈕）與曲目詳細資訊。
* `/queue`：查看分頁待播清單。
* `/top [範圍]`：查看本服本月、本服歷史或全站本月熱門點播榜。
* `/seek <時間>`：跳轉播放進度（例：`1:30` 或 `90`）。
* `/equalizer`：切換即時 DSP 等化器效果（切換時會有少許延遲）。
* `/previous`：回到上一首播放紀錄中的歌曲。
* `/pause`：暫停目前播放。
* `/resume`：繼續播放已暫停的曲目。
* `/skip`：跳過當前歌曲（支援投票與管理員覆寫）。
* `/skipto <序號>`：跳轉至清單中指定編號的歌曲。
* `/remove <序號>`：移除待播清單中指定編號的歌曲。
* `/clear`：清空待播隊列中的所有歌曲。
* `/loop`：切換關閉、單曲循環或清單循環。
* `/shuffle`：隨機打亂目前待播隊列。
* `/autoleave`：切換無人自動離線功能（24/7 常駐掛台開關）。
* `/volume <1-200>`：調整即時播放音量。
* `/stop`：清空隊列、停止播放並離開語音頻道。

### 授權協議與署名規範
本專案採用 GNU Affero General Public License v3.0 (AGPL-3.0) 授權。
* 原創作者：BaoGe
* 官方網站：https://musicbot.bybaoge.com
* 官方社群：https://discord.gg/92BB9zGRmS
依據 AGPL-3.0 第 7 條規定，任何修改、衍生版本或伺服器託管均必須完整保留原作者署名、官方網站與社群連結。

[回到頂部](#language-navigation--語言導覽--语言导航--言語ナビゲーション)

---

<a id="简体中文"></a>
## 简体中文

### 项目简介
BaoGe Music Bot 是一款专为录音室级高保真音质设计的 Discord 音乐机器人，具备全平台解析、原音纯化算法与动态控制面板。

### 核心功能
* 混合高音质引擎 (v3.3.0)：以原生 Lavalink 4.2+（支持 Discord DAVE E2EE 语音、纯 Opus 直通串流、15 段即时硬件 DSP EQ 与 Active-Standby 多节点 HA 容灾）为核心，搭配内部 HTTP `AudioBridge`（内置 `YT_PROXY` HTTP/SOCKS5 中继）支持街声、B 站与代理串流，并保留独立 FFmpeg 自动备用。
* 双机分流与免费 DJ 控制：原生与 Docker 双机器人分流架构（通过 `.env.bot2` 共享 Lavalink / PoToken 与热重启状态恢复），免费开放 `/djrole` 权限管控。
* 自动化 YouTube PoToken 与 VPS 防风控：`start_native.bat` 与 `docker-compose.yml` 内置 `bgutil-ytdlp-pot-provider`，Docker 内置 Deno JS Runtime（支持 EJS 与 Cookies），并提供 `YT_PROXY` 让 VPS 可仅针对 YouTube 走干净代理出口。
* 全平台音频支持：原生解析 YouTube、YouTube Music、Bilibili、StreetVoice（街声 HLS 直链）、KKBOX（Widget 穿透）、Spotify、Apple Music 与 SoundCloud。
* 原音纯化过滤器：自动过滤现场演唱（Live）、非官方翻唱（Cover）与杂音，确保输出高音质母带。
* 智能电台续播：播放列表播毕后，自动衔接官方广播推荐曲目，音乐不中断。
* 动态 DSP 均衡器与歌词：实时套用 15 段均衡器（原音、重低音、人声清晰、通透高音）、无缝 ±15 秒快进快退，以及 `/lyrics` 歌词查询。
* 多语言架构：自动检测服务器默认语系，并支持使用 `/language` 或 `/lg` 实时切换（繁中、简中、英文、日文）。
* 可视化控制面板：点歌自动唤出动态进度条与全功能按钮操作界面。

### 快速部署 (原生 Windows 或 Docker)
* **原生 Windows**：将 `Lavalink.jar`（v4.2+）放入 `lavalink/`，复制 `.env.example` 为 `.env` 与 `lavalink/application.example.yml` 为 `lavalink/application.yml`，双击 `start_native.bat`。
* **Docker**：
1. 下载项目源码：
   git clone https://github.com/baooooge/baoge-music.git
   cd baoge-music

2. 配置环境变量与 Lavalink：
   cp .env.example .env
   cp lavalink/application.example.yml lavalink/application.yml
   (编辑 .env 并填入你的 DISCORD_TOKEN)
   (Spotify、YouTube Data API v3、KKBOX 等平台 API 密钥均为选填，留空也会自动使用内置解析)

3. 启动服务：
   docker compose up -d --build

### 指令列表
* `/play <歌名/网址>`：播放指定歌曲或平台播放列表。
* `/lyrics [歌名] [歌手]`：查询当前播放歌曲或指定曲目的歌词。
* `/language` (`/lg`)：设置服务器界面语言。
* `/nowplaying` (`/np`)：查看当前实时播放进度条（附刷新按钮）与曲目详细信息。
* `/queue`：查看分页待播列表。
* `/top [范围]`：查看本服本月、本服历史或全站本月热门点播榜。
* `/seek <时间>`：跳转播放进度（例如：`1:30` 或 `90`）。
* `/equalizer`：切换实时 DSP 均衡器效果（切换时会有少许延迟）。
* `/previous`：回到上一首播放记录中的歌曲。
* `/pause`：暂停当前播放。
* `/resume`：继续播放已暂停的曲目。
* `/skip`：跳过当前歌曲（支持投票与管理员覆盖）。
* `/skipto <序号>`：跳转至列表中指定编号的歌曲。
* `/remove <序号>`：移除待播列表中指定编号的歌曲。
* `/clear`：清空待播队列中的所有歌曲。
* `/loop`：切换关闭、单曲循环或列表循环。
* `/shuffle`：随机打乱当前待播队列。
* `/autoleave`：切换无人自动离线功能（24/7 常驻挂台开关）。
* `/volume <1-200>`：调整实时播放音量。
* `/stop`：清空队列、停止播放并离开语音频道。

### 开源协议与署名规范
本项目采用 GNU Affero General Public License v3.0 (AGPL-3.0) 授权。
* 原创作者：BaoGe
* 官方网站：[https://musicbot.bybaoge.com](https://musicbot.bybaoge.com)
* 官方社群：[https://discord.gg/92BB9zGRmS](https://discord.gg/92BB9zGRmS)
依据 AGPL-3.0 第 7 条规定，任何修改、衍生版本或服务器托管均必须完整保留原作者署名、官方网站与社群链接。

[回到顶部](#language-navigation--語言導覽--语言导航--言語ナビゲーション)

---

<a id="日本語"></a>
## 日本語

### プロジェクト概要
BaoGe Music Bot は、スタジオ品質の高音質再生、マルチプラットフォーム解析、および直感的な操作パネルを備えた Discord 音楽ボットです。

### 主な功能
* ハイブリッド高音質エンジン (v3.3.0): Lavalink 4.2+（DAVE E2EE 音声、Opus ストリーミング、15 バンド DSP EQ、Active-Standby マルチノード HA）と内部 HTTP `AudioBridge`（`YT_PROXY` HTTP/SOCKS5 リレー内蔵）および自動 FFmpeg フォールバックで構成。
* マルチインスタンス & 無料 DJ 管理: `.env.bot2` による 2 号機運用（Lavalink / PoToken 共有・ホットリスタート復元対応）と無料の `/djrole` 権限管理を搭載。
* 自動 YouTube PoToken & VPS 対策: `start_native.bat` と `docker-compose.yml` に `bgutil-ytdlp-pot-provider` を統合し、Docker に Deno JS ランタイムを同梱。`YT_PROXY` による YouTube 専用プロキシ設定にも対応。
* マルチプラットフォーム対応: YouTube、YouTube Music、Bilibili、StreetVoice（HLS 直リンク抽出）、KKBOX（Widget 解析）、Spotify、Apple Music、SoundCloud。
* ピュアオーディオフィルター: ライブ録音（Live）や非公式カバー（Cover）を自動除外し、スタジオマスター音源を再生。
* 自動連続再生: キュー終了時に公式ラジオミックスから推薦曲を自動再生。
* リアルタイム DSP イコライザー & 歌詞: 15 バンド EQ プリセット（原音、低音強化、ボーカル強調、高音明瞭）、±15 秒シームレススキップ、および `/lyrics` 歌詞検索。
* 多言語サポート: サーバーの言語設定を自動認識。`/language` または `/lg` で手動切り替え可能（日本語、英語、繁体字、簡体字）。
* インタラクティブ操作パネル: 再生時に視覚的な進行バーと操作ボタンを自動生成。

### クイックスタート (Windows ネイティブ / Docker)
* **Windows ネイティブ**: `Lavalink.jar`（v4.2+）を `lavalink/` に配置し、`.env.example` を `.env`、`lavalink/application.example.yml` を `lavalink/application.yml` にコピーして `start_native.bat` を実行。
* **Docker**:
1. リポジトリのクローン:
   git clone https://github.com/baooooge/baoge-music.git
   cd baoge-music

2. 環境変数と Lavalink の設定:
   cp .env.example .env
   cp lavalink/application.example.yml lavalink/application.yml
   (.env を編集して DISCORD_TOKEN を入力)
   (Spotify / YouTube Data API v3 / KKBOX などの API キーはすべて任意です。未設定でも内蔵パーサーで動作します)

3. コンテナの起動:
   docker compose up -d --build

### コマンド一覧
* `/play <曲名/URL>`: 曲やプレイリストの再生。
* `/lyrics [曲名] [アーティスト]`: 再生中または指定した曲の歌詞を表示。
* `/language` (`/lg`): サーバー言語の設定。
* `/nowplaying` (`/np`): 現在再生中の進捗バー（更新ボタン付き）と曲情報を表示。
* `/queue`: 待機キューの確認。
* `/top [範囲]`: サーバー内・全体のおすすめ再生ランキングを表示。
* `/seek <時間>`: 再生位置の指定（例: `1:30` または `90`）。
* `/equalizer`: イコライザープリセットの切り替え（切り替え時にわずかな遅延が発生します）。
* `/previous`: 履歴から前の曲に戻る。
* `/pause`: 再生を一時停止。
* `/resume`: 一時停止中の再生を再開。
* `/skip`: 現在の曲をスキップ（投票および管理者特権に対応）。
* `/skipto <番号>`: キュー内の指定曲へジャンプ。
* `/remove <番号>`: キュー内の指定した曲を削除。
* `/clear`: 待機キューをすべて空にする。
* `/loop`: ループなし、1曲ループ、全体ループの切り替え。
* `/shuffle`: キュー内の曲順をシャッフル。
* `/autoleave`: ボイスチャンネル無人時の自動退出切り替え（24/7 常駐対応）。
* `/volume <1-200>`: 音量の調整。
* `/stop`: 再生を停止し、キューを削除してボイスチャンネルから退出。

### ライセンスと帰属表示
本プロジェクトは GNU Affero General Public License v3.0 (AGPL-3.0) に基づいて公開されています。
* 原作者: BaoGe
* 公式サイト: [https://musicbot.bybaoge.com](https://musicbot.bybaoge.com)
* 公式コミュニティ: [https://discord.gg/92BB9zGRmS](https://discord.gg/92BB9zGRmS)
AGPL-3.0 第 7 条に基づき、本ソフトウェアの改変、再配布、およびホスティングにおいては、原作者の帰属表示、公式サイト、およびコミュニティリンクの維持が義務付けられています。

[トップへ戻る](#language-navigation--語言導覽--语言导航--言語ナビゲーション)


## Disclaimer
This project is an open-source tool developed strictly for educational, personal research, and fair-use study purposes. 
It does not store, host, distribute, or cache any copyrighted audio files or media streams. All audio playback, metadata parsing, and stream routing are initiated and resolved directly on the end-user's local host through publicly accessible network endpoints. 
The developer assumes no responsibility or liability for any misuse, copyright infringement, or violation of third-party Terms of Service resulting from the operation of this software.
