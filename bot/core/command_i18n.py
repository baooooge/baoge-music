import hashlib
import json
from typing import Dict, Optional

import discord
from discord import app_commands


COMMAND_LOCALIZATIONS: Dict[str, Dict[discord.Locale, str]] = {
    # Commands
    "cmd_play": {
        discord.Locale.taiwan_chinese: "播放歌曲或平台播放清單",
        discord.Locale.chinese: "播放歌曲或平台播放列表",
        discord.Locale.japanese: "曲またはプレイリストを再生します",
    },
    "cmd_language": {
        discord.Locale.taiwan_chinese: "設定伺服器顯示語言",
        discord.Locale.chinese: "设置服务器显示语言",
        discord.Locale.japanese: "サーバーの表示言語を設定します",
    },
    "cmd_lg": {
        discord.Locale.taiwan_chinese: "設定伺服器顯示語言（簡寫）",
        discord.Locale.chinese: "设置服务器显示语言（缩写）",
        discord.Locale.japanese: "サーバーの表示言語を設定します（短縮）",
    },
    "cmd_previous": {
        discord.Locale.taiwan_chinese: "播放上一首歌曲",
        discord.Locale.chinese: "播放上一首歌曲",
        discord.Locale.japanese: "前の曲を再生します",
    },
    "cmd_seek": {
        discord.Locale.taiwan_chinese: "跳轉至指定播放時間",
        discord.Locale.chinese: "跳转至指定播放时间",
        discord.Locale.japanese: "再生位置を指定時間へ移動します",
    },
    "cmd_autoleave": {
        discord.Locale.taiwan_chinese: "切換無人自動離線 / 24/7 常駐模式",
        discord.Locale.chinese: "切换无人自动离线 / 24/7 常驻模式",
        discord.Locale.japanese: "無人時の自動退出 / 24時間常駐を切り替えます",
    },
    "cmd_skip": {
        discord.Locale.taiwan_chinese: "跳過當前播放歌曲（支援投票）",
        discord.Locale.chinese: "跳过当前播放歌曲（支持投票）",
        discord.Locale.japanese: "再生中の曲をスキップします（投票対応）",
    },
    "cmd_skipto": {
        discord.Locale.taiwan_chinese: "跳轉至待播清單中的指定曲目",
        discord.Locale.chinese: "跳转至待播列表中的指定曲目",
        discord.Locale.japanese: "キュー内の指定番号の曲へジャンプします",
    },
    "cmd_pause": {
        discord.Locale.taiwan_chinese: "暫停當前播放",
        discord.Locale.chinese: "暂停当前播放",
        discord.Locale.japanese: "再生を一時停止します",
    },
    "cmd_resume": {
        discord.Locale.taiwan_chinese: "繼續播放音樂",
        discord.Locale.chinese: "继续播放音乐",
        discord.Locale.japanese: "再生を再開します",
    },
    "cmd_stop": {
        discord.Locale.taiwan_chinese: "停止播放、清空隊列並離開語音頻道",
        discord.Locale.chinese: "停止播放、清空队列并离开语音频道",
        discord.Locale.japanese: "再生を停止し、キューを消去して退出します",
    },
    "cmd_queue": {
        discord.Locale.taiwan_chinese: "查看目前待播清單",
        discord.Locale.chinese: "查看当前待播列表",
        discord.Locale.japanese: "現在の再生キューを表示します",
    },
    "cmd_nowplaying": {
        discord.Locale.taiwan_chinese: "查看當前播放進度與曲目資訊",
        discord.Locale.chinese: "查看当前播放进度与曲目信息",
        discord.Locale.japanese: "再生中の曲の進捗と詳細を表示します",
    },
    "cmd_np": {
        discord.Locale.taiwan_chinese: "查看當前播放進度與曲目資訊（簡寫）",
        discord.Locale.chinese: "查看当前播放进度与曲目信息（缩写）",
        discord.Locale.japanese: "再生中の曲の進捗と詳細を表示します（短縮）",
    },
    "cmd_lyrics": {
        discord.Locale.taiwan_chinese: "查詢當前歌曲或指定歌名的歌詞",
        discord.Locale.chinese: "查询当前歌曲或指定歌名的歌词",
        discord.Locale.japanese: "再生中または指定した曲の歌詞を表示します",
    },
    "cmd_volume": {
        discord.Locale.taiwan_chinese: "調整播放音量百分比（1 - 200）",
        discord.Locale.chinese: "调整播放音量百分比（1 - 200）",
        discord.Locale.japanese: "再生音量を調整します（1 - 200%）",
    },
    "cmd_equalizer": {
        discord.Locale.taiwan_chinese: "切換 EQ 預設（切換會有少許延遲）",
        discord.Locale.chinese: "切换 EQ 预设（切换会有少许延迟）",
        discord.Locale.japanese: "EQ プリセットを切替（反映に少し遅延があります）",
    },
    "cmd_filter": {
        discord.Locale.taiwan_chinese: "套用即時 DSP 音效濾鏡（VIP 專屬）",
        discord.Locale.chinese: "应用实时 DSP 音效滤镜（VIP 专属）",
        discord.Locale.japanese: "リアルタイム DSP エフェクトを適用（VIP 限定）",
    },
    "cmd_premium": {
        discord.Locale.taiwan_chinese: "管理 Patreon VIP 伺服器名額與查詢特權狀態",
        discord.Locale.chinese: "管理 Patreon VIP 服务器名额与查询特权状态",
        discord.Locale.japanese: "Patreon VIP サーバースロット管理・特典状況の確認",
    },
    "cmd_djrole": {
        discord.Locale.taiwan_chinese: "設定或取消播放控制專屬的 DJ 身分組",
        discord.Locale.chinese: "设置或取消播放控制专属的 DJ 身份组",
        discord.Locale.japanese: "再生操作を許可する DJ ロールを設定／解除",
    },
    "cmd_shuffle": {
        discord.Locale.taiwan_chinese: "隨機打亂目前待播隊列",
        discord.Locale.chinese: "随机打乱当前待播队列",
        discord.Locale.japanese: "再生キューの曲順をシャッフルします",
    },
    "cmd_loop": {
        discord.Locale.taiwan_chinese: "設定循環播放模式",
        discord.Locale.chinese: "设置循环播放模式",
        discord.Locale.japanese: "ループ再生モードを設定します",
    },
    "cmd_remove": {
        discord.Locale.taiwan_chinese: "從待播清單移除指定曲目",
        discord.Locale.chinese: "从待播列表移除指定曲目",
        discord.Locale.japanese: "指定した番号の曲をキューから削除します",
    },
    "cmd_clear": {
        discord.Locale.taiwan_chinese: "清空目前待播清單",
        discord.Locale.chinese: "清空当前待播列表",
        discord.Locale.japanese: "再生キューをすべて消去します",
    },
    "cmd_top": {
        discord.Locale.taiwan_chinese: "查看本月或歷來熱門音樂排行榜",
        discord.Locale.chinese: "查看本月或历史热门音乐排行榜",
        discord.Locale.japanese: "今月・歴代の人気音楽ランキングを表示します",
    },
    "cmd_reload": {
        discord.Locale.taiwan_chinese: "[擁有者專用] 熱重載核心模組與語系",
        discord.Locale.chinese: "[拥有者专用] 热重载核心模块与语言",
        discord.Locale.japanese: "[オーナー専用] コアモジュールと翻訳を再読み込みします",
    },
    "cmd_restart": {
        discord.Locale.taiwan_chinese: "[擁有者專用] 零中斷完全熱重啟（保留正在播放的音樂）",
        discord.Locale.chinese: "[拥有者专用] 零中断完全热重启（保留正在播放的音乐）",
        discord.Locale.japanese: "[オーナー専用] ゼロダウンタイム完全ホット再起動（再生中の音楽を維持）",
    },
    "cmd_broadcast": {
        discord.Locale.taiwan_chinese: "[擁有者專用] 向所有伺服器推播官方公告",
        discord.Locale.chinese: "[拥有者专用] 向所有服务器推送官方公告",
        discord.Locale.japanese: "[オーナー専用] 全サーバーにお知らせを配信します",
    },

    # Parameters
    "arg_search": {
        discord.Locale.taiwan_chinese: "歌曲名稱或支援平台網址（YouTube、Spotify、街聲等）",
        discord.Locale.chinese: "歌曲名称或支持平台网址（YouTube、Spotify、街声等）",
        discord.Locale.japanese: "曲名または対応プラットフォームのURL",
    },
    "arg_lang": {
        discord.Locale.taiwan_chinese: "要套用到此伺服器的語言",
        discord.Locale.chinese: "要应用到此服务器的语言",
        discord.Locale.japanese: "このサーバーに適用する言語",
    },
    "arg_timestamp": {
        discord.Locale.taiwan_chinese: "目標時間，例如 1:30 或 90",
        discord.Locale.chinese: "目标时间，例如 1:30 或 90",
        discord.Locale.japanese: "移動先の時間（例: 1:30 または 90）",
    },
    "arg_index": {
        discord.Locale.taiwan_chinese: "待播清單中的歌曲編號（從 1 開始）",
        discord.Locale.chinese: "待播列表中的歌曲编号（从 1 开始）",
        discord.Locale.japanese: "キュー内の曲番号（1から）",
    },
    "arg_query": {
        discord.Locale.taiwan_chinese: "選填：輸入想查詢的歌名",
        discord.Locale.chinese: "选填：输入想查询的歌名",
        discord.Locale.japanese: "任意：検索したい曲名",
    },
    "arg_lyrics_artist": {
        discord.Locale.taiwan_chinese: "選填：輸入歌手或藝人名稱以提升準確度",
        discord.Locale.chinese: "选填：输入歌手或艺人名称以提升准确度",
        discord.Locale.japanese: "任意：精度を高めるためアーティスト名を指定",
    },
    "arg_level": {
        discord.Locale.taiwan_chinese: "音量百分比（1 到 200）",
        discord.Locale.chinese: "音量百分比（1 到 200）",
        discord.Locale.japanese: "音量パーセンテージ（1〜200）",
    },
    "arg_preset": {
        discord.Locale.taiwan_chinese: "選擇音訊等化器預設效果",
        discord.Locale.chinese: "选择音频均衡器预设效果",
        discord.Locale.japanese: "イコライザーのプリセットを選択",
    },
    "arg_filter_preset": {
        discord.Locale.taiwan_chinese: "選擇即時音效濾鏡",
        discord.Locale.chinese: "选择实时音效滤镜",
        discord.Locale.japanese: "オーディオエフェクトを選択",
    },
    "arg_premium_action": {
        discord.Locale.taiwan_chinese: "選擇操作：查詢狀態、啟用本群 VIP 或釋放名額",
        discord.Locale.chinese: "选择操作：查询状态、启用本群 VIP 或释放名额",
        discord.Locale.japanese: "操作を選択：状態確認・サーバー VIP 有効化・解除",
    },
    "arg_dj_role": {
        discord.Locale.taiwan_chinese: "要設為 DJ 的身分組（留空則關閉 DJ 權限限制）",
        discord.Locale.chinese: "要设为 DJ 的身份组（留空则关闭 DJ 权限限制）",
        discord.Locale.japanese: "DJ として設定するロール（空欄で DJ 制限を解除）",
    },
    "arg_mode": {
        discord.Locale.taiwan_chinese: "選擇循環播放模式",
        discord.Locale.chinese: "选择循环播放模式",
        discord.Locale.japanese: "ループモードを選択",
    },
    "arg_top_scope": {
        discord.Locale.taiwan_chinese: "選擇排行榜統計範圍（預設為本月本群）",
        discord.Locale.chinese: "选择排行榜统计范围（默认为本月本群）",
        discord.Locale.japanese: "ランキングの集計範囲を選択（既定：今月のサーバー）",
    },
    "arg_autoleave_mode": {
        discord.Locale.taiwan_chinese: "選填：直接指定開啟或關閉（留空則自動切換）",
        discord.Locale.chinese: "选填：直接指定开启或关闭（留空则自动切换）",
        discord.Locale.japanese: "任意：オン／オフを指定（未指定で切り替え）",
    },
    "arg_broadcast_message": {
        discord.Locale.taiwan_chinese: "公告內文內容",
        discord.Locale.chinese: "公告正文内容",
        discord.Locale.japanese: "お知らせの本文",
    },
    "arg_broadcast_title": {
        discord.Locale.taiwan_chinese: "公告標題（選填）",
        discord.Locale.chinese: "公告标题（选填）",
        discord.Locale.japanese: "お知らせのタイトル（任意）",
    },

    # Choices
    "choice_lang_zh_tw": {
        discord.Locale.taiwan_chinese: "繁體中文",
        discord.Locale.chinese: "繁体中文",
        discord.Locale.japanese: "繁体字中国語 (zh_TW)",
    },
    "choice_lang_zh_cn": {
        discord.Locale.taiwan_chinese: "簡體中文",
        discord.Locale.chinese: "简体中文",
        discord.Locale.japanese: "簡体字中国語 (zh_CN)",
    },
    "choice_lang_en_us": {
        discord.Locale.taiwan_chinese: "English（英文）",
        discord.Locale.chinese: "English（英文）",
        discord.Locale.japanese: "英語 (English)",
    },
    "choice_lang_ja_jp": {
        discord.Locale.taiwan_chinese: "日本語（日文）",
        discord.Locale.chinese: "日语 (日本語)",
        discord.Locale.japanese: "日本語",
    },
    "choice_eq_flat": {
        discord.Locale.taiwan_chinese: "關閉",
        discord.Locale.chinese: "关闭",
        discord.Locale.japanese: "オフ",
    },
    "choice_eq_bass": {
        discord.Locale.taiwan_chinese: "重低音",
        discord.Locale.chinese: "重低音",
        discord.Locale.japanese: "重低音",
    },
    "choice_eq_vocal": {
        discord.Locale.taiwan_chinese: "人聲",
        discord.Locale.chinese: "人声",
        discord.Locale.japanese: "ボーカル",
    },
    "choice_eq_treble": {
        discord.Locale.taiwan_chinese: "高音",
        discord.Locale.chinese: "高音",
        discord.Locale.japanese: "高音",
    },
    "choice_loop_off": {
        discord.Locale.taiwan_chinese: "關閉循環",
        discord.Locale.chinese: "关闭循环",
        discord.Locale.japanese: "ループオフ",
    },
    "choice_loop_single": {
        discord.Locale.taiwan_chinese: "單曲循環",
        discord.Locale.chinese: "单曲循环",
        discord.Locale.japanese: "1曲ループ",
    },
    "choice_loop_queue": {
        discord.Locale.taiwan_chinese: "清單循環",
        discord.Locale.chinese: "列表循环",
        discord.Locale.japanese: "キューループ",
    },
    "choice_top_guild_month": {
        discord.Locale.taiwan_chinese: "本月本群熱門榜",
        discord.Locale.chinese: "本月本群热门榜",
        discord.Locale.japanese: "今月のサーバーランキング",
    },
    "choice_top_guild_all": {
        discord.Locale.taiwan_chinese: "本群歷來總榜",
        discord.Locale.chinese: "本群历史总榜",
        discord.Locale.japanese: "サーバー歴代ランキング",
    },
    "choice_top_global_month": {
        discord.Locale.taiwan_chinese: "本月全服熱門榜",
        discord.Locale.chinese: "本月全服热门榜",
        discord.Locale.japanese: "今月の全体人気ランキング",
    },
    "choice_on": {
        discord.Locale.taiwan_chinese: "開啟",
        discord.Locale.chinese: "开启",
        discord.Locale.japanese: "オン",
    },
    "choice_off": {
        discord.Locale.taiwan_chinese: "關閉",
        discord.Locale.chinese: "关闭",
        discord.Locale.japanese: "オフ",
    },
    "choice_filter_off": {
        discord.Locale.taiwan_chinese: "關閉濾鏡",
        discord.Locale.chinese: "关闭滤镜",
        discord.Locale.japanese: "オフ",
    },
    "choice_filter_nightcore": {
        discord.Locale.taiwan_chinese: "Nightcore（加速升調）",
        discord.Locale.chinese: "Nightcore（加速升调）",
        discord.Locale.japanese: "Nightcore（高速・高音）",
    },
    "choice_filter_8d": {
        discord.Locale.taiwan_chinese: "8D 環繞音效",
        discord.Locale.chinese: "8D 环绕音效",
        discord.Locale.japanese: "8D 立体音響",
    },
    "choice_filter_vaporwave": {
        discord.Locale.taiwan_chinese: "Vaporwave（慢速降調）",
        discord.Locale.chinese: "Vaporwave（慢速降调）",
        discord.Locale.japanese: "Vaporwave（低速・低音）",
    },
    "choice_filter_karaoke": {
        discord.Locale.taiwan_chinese: "Karaoke（KTV 消人聲）",
        discord.Locale.chinese: "Karaoke（KTV 消人声）",
        discord.Locale.japanese: "カラオケ（ボーカル除去）",
    },
    "choice_filter_lowpass": {
        discord.Locale.taiwan_chinese: "柔和低通濾波",
        discord.Locale.chinese: "柔和低通滤波",
        discord.Locale.japanese: "ローパスフィルタ",
    },
    "choice_premium_status": {
        discord.Locale.taiwan_chinese: "查詢狀態與額度",
        discord.Locale.chinese: "查询状态与额度",
        discord.Locale.japanese: "ステータスとスロット確認",
    },
    "choice_premium_activate": {
        discord.Locale.taiwan_chinese: "啟用本伺服器全體 VIP",
        discord.Locale.chinese: "启用本服务器全体 VIP",
        discord.Locale.japanese: "このサーバーの VIP を有効化",
    },
    "choice_premium_deactivate": {
        discord.Locale.taiwan_chinese: "釋放本伺服器 VIP 名額",
        discord.Locale.chinese: "释放本服务器 VIP 名额",
        discord.Locale.japanese: "このサーバーの VIP を解除",
    },
}


def T(default_en: str, key: str) -> app_commands.locale_str:
    """Create a locale_str tagged with a lookup key for CommandTranslator."""
    return app_commands.locale_str(default_en, key=key)


def get_localization_hash() -> str:
    """Compute a stable hash of all slash command localizations for sync invalidation."""
    serializable = {
        key: {loc.value: text for loc, text in sorted(locs.items(), key=lambda x: x[0].value)}
        for key, locs in sorted(COMMAND_LOCALIZATIONS.items())
    }
    return hashlib.sha256(json.dumps(serializable, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


class CommandTranslator(app_commands.Translator):
    """Translates slash command descriptions, parameters, and choices per Discord client locale."""

    async def translate(
        self,
        string: app_commands.locale_str,
        locale: discord.Locale,
        context: app_commands.TranslationContext,
    ) -> Optional[str]:
        key = string.extras.get("key")
        if not key:
            return None
        table = COMMAND_LOCALIZATIONS.get(key)
        if not table:
            return None
        val = table.get(locale)
        if val is None and str(locale).lower() == "zh-hk":
            val = table.get(discord.Locale.taiwan_chinese)
        return val
