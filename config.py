import os

# ==========================================
# টেলিগ্রাম এপিআই ও বট কনফিগারেশন
# (আপনার তথ্যগুলো এখানে বসান অথবা এনভায়রনমেন্ট ভেরিয়েবল হিসেবে দিন)
# ==========================================

# my.telegram.org থেকে পাওয়া API_ID (পূর্ণসংখ্যা / Integer)
API_ID = int(os.getenv("API_ID", "31337168"))

# my.telegram.org থেকে পাওয়া API_HASH (স্ট্রিং)
API_HASH = os.getenv("API_HASH", "c097ac70ea751244d31dd305a4c0fa64")

# @BotFather থেকে পাওয়া BOT_TOKEN (স্ট্রিং)
BOT_TOKEN = os.getenv("BOT_TOKEN", "8961850067:AAFnVobI1Hee2zz3BGN3oxGldbeL82qLNhE")

# শুধুমাত্র নির্দিষ্ট ইউজার বট ব্যবহার করতে চাইলে তাদের Telegram User ID দিন।
# খালি রাখলে [] সবাই ব্যবহার করতে পারবে। যেমন: [123456789, 987654321]
ALLOWED_USERS: list[int] = []


# ==========================================
# ফোল্ডার ও অ্যাসেট পাথ কনফিগারেশন
# ==========================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")

# প্রয়োজনীয় ফোল্ডারগুলো না থাকলে স্বয়ংক্রিয়ভাবে তৈরি করে নেবে
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)

# অ্যাসেট ফাইলের পাথ (এই ফাইলগুলো ./assets/ ফোল্ডারে রাখতে হবে)
LEFT_OVERLAY_PATH = os.path.join(ASSETS_DIR, "left_overlay.png")
RIGHT_OVERLAY_PATH = os.path.join(ASSETS_DIR, "right_overlay.png")
FONT_PATH = os.path.join(ASSETS_DIR, "font.ttf")


# ==========================================
# ভিডিও এডিটিং ও FFmpeg সেটিংস
# ==========================================

# আউটপুট ফ্রেম সাইজ অপশন (540 = টার্বো স্পিড, 720 = দ্রুত ও ব্যালেন্সড, 1080 = ফুল HD)
CANVAS_SIZE = 540
CANVAS_OPTIONS = [540, 720, 1080]

# নিচের বাম ও ডান PNG ওভারলের উচ্চতা (১০৮০ পিক্সেল সাপেক্ষে — ৫৪০/৭২০ হলে অনুপাত অনুযায়ী স্কেল হবে)
OVERLAY_HEIGHT = 370
OVERLAY_MAX_WIDTH = 480

# উপরের কালো অংশের বাংলা টেক্সটের ডিফল্ট সেটিংস
DEFAULT_TITLE = "আজকের পর্ব"
TEXT_COLOR = "#FFFFFF"

# এডিট করা ভিডিওর ফাইলনেম ও স্টাইলিশ ক্যাপশনের শেষে চ্যানেল ট্যাগ
CHANNEL_TAG = os.getenv("CHANNEL_TAG", "@starjolsatv")

# ভিডিও স্পিড অপশনসমূহ (অডিও ও ভিডিও একসাথে সিঙ্ক থাকবে)
DEFAULT_SPEED = 1.08
SPEED_OPTIONS = [1.0, 1.05, 1.08, 1.12, 1.15]

# ব্যাকগ্রাউন্ড মিউজিক মিক্সিং ও ভয়েস ডিসগাইজ সেটিংস (মূল সাউন্ড + আপনার অডিও একসাথে মিশে ভয়েস অপরিচিত ও কপিরাইট-সেফ করতে)
DEFAULT_BGM_VOLUME = 0.45
BGM_VOLUME_OPTIONS = [0.30, 0.45, 0.60, 0.75]

DEFAULT_VOICE_MODE = "disguise"
YT_DEFAULT_VOICE_MODE = "mcn"
VOICE_MODE_OPTIONS = ["mcn", "disguise", "deep", "sweet", "light", "off"]
VOICE_PITCH_MAP = {
    "mcn": 1.075,
    "disguise": 1.125,
    "deep": 0.890,
    "sweet": 1.145,
    "light": 1.065,
    "off": 1.0,
}

# অটো জুম-ইন / জুম-আউট (Zoom In/Out) ও ফুল-উইডথ ফ্রেম সেটিংস
DEFAULT_ZOOM_MODE = "medium"
ZOOM_MODE_OPTIONS = ["medium", "strong", "light", "off"]
# (inset_ratio, zoom_amp, cycle_seconds, contrast, saturation)
ZOOM_SETTINGS_MAP = {
    "light": (1.00, 0.055, 7.5, 1.04, 1.06),
    "medium": (1.00, 0.085, 6.0, 1.05, 1.09),
    "strong": (1.00, 0.130, 5.0, 1.06, 1.11),
    "off": (1.00, 0.0, 0.0, 1.03, 1.05),
}

# ভিডিও ভাগ (Split) করার ডিফল্ট মিনিট অপশনসমূহ
SPLIT_OPTIONS_MINUTES = [5, 10, 15, 20, 30]

# FFmpeg এনকোডিং সেটিংস ("ultrafast" সবচেয়ে দ্রুত, maxrate দিলে ফাইল সাইজ ছোট থাকে ও আপলোড দ্রুত হয়)
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "ultrafast")
FFMPEG_CRF = os.getenv("FFMPEG_CRF", "26")
FFMPEG_MAXRATE_540 = os.getenv("FFMPEG_MAXRATE_540", "900k")
FFMPEG_BUFSIZE_540 = os.getenv("FFMPEG_BUFSIZE_540", "1800k")
FFMPEG_MAXRATE_720 = os.getenv("FFMPEG_MAXRATE_720", "1250k")
FFMPEG_BUFSIZE_720 = os.getenv("FFMPEG_BUFSIZE_720", "2500k")
FFMPEG_MAXRATE_1080 = os.getenv("FFMPEG_MAXRATE_1080", "2000k")
FFMPEG_BUFSIZE_1080 = os.getenv("FFMPEG_BUFSIZE_1080", "4000k")
MAX_OUTPUT_FPS = 25
YT_OUTPUT_FPS = 24
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "128k")

# YouTube Copyright Tool সেটিংস (MCN অ্যান্টি-কপিরাইট ডিএসপি + এজ ক্রপ + 480p টার্বো মোড)
YT_DEFAULT_HEIGHT = 480
YT_CANVAS_OPTIONS = [480, 720, 1080, 0]  # 0 মানে অরিজিনাল IBG সাইজ
YT_DEFAULT_SPEED = 1.0
YT_SPEED_OPTIONS = [1.0, 1.05, 1.10]
YT_DEFAULT_BGM_VOLUME = 0.45
YT_DEFAULT_MCN_CROP = True
YT_MCN_CROP_DIVISOR = 1.16
YT_MAXRATE_480 = os.getenv("YT_MAXRATE_480", "1000k")
YT_BUFSIZE_480 = os.getenv("YT_BUFSIZE_480", "2000k")
YT_MAXRATE_720 = os.getenv("YT_MAXRATE_720", "1350k")
YT_BUFSIZE_720 = os.getenv("YT_BUFSIZE_720", "2700k")
YT_MAXRATE_1080 = os.getenv("YT_MAXRATE_1080", "2200k")
YT_BUFSIZE_1080 = os.getenv("YT_BUFSIZE_1080", "4400k")

# TikTok 9:16 এডিটিং টুল সেটিংস (উপরে ঐচ্ছিক ওভারলে + মাঝখানে মূল ভিডিও + নিচে স্টাইলিশ বাংলা লেখা)
TK_DEFAULT_WIDTH = 720  # 540 (540x960), 720 (720x1280), 1080 (1080x1920)
TK_CANVAS_WIDTHS = [540, 720, 1080]
TK_SPLIT_OPTIONS = [1, 2, 3, 5, 10]
TK_DEFAULT_SPLIT_MINUTES = 2
TK_MAXRATE_540 = os.getenv("TK_MAXRATE_540", "900k")
TK_BUFSIZE_540 = os.getenv("TK_BUFSIZE_540", "1800k")
TK_MAXRATE_720 = os.getenv("TK_MAXRATE_720", "1400k")
TK_BUFSIZE_720 = os.getenv("TK_BUFSIZE_720", "2800k")
TK_MAXRATE_1080 = os.getenv("TK_MAXRATE_1080", "2400k")
TK_BUFSIZE_1080 = os.getenv("TK_BUFSIZE_1080", "4800k")

# Facebook ভিডিও হাইলাইট টুল সেটিংস (সেরা ইন্টারেস্টিং মুহূর্ত বেছে ৩/৪/৫/১০ মিনিটের হাইলাইট তৈরি)
HL_DEFAULT_MINUTES = 3
HL_DURATION_OPTIONS = [3, 4, 5, 10]

# ভিডিও কাটিং টুল (Video Cutter / Splitter) সেটিংস
CUT_DEFAULT_MINUTES = 2
CUT_SPLIT_OPTIONS = [2, 3, 5, 10, 15, 20, 30]

# লাইভ স্ট্রিমিং টুল (Facebook Live / YouTube Live / Both RTMP) সেটিংস
LIVE_DEFAULT_PLATFORM = "fb"  # "fb" | "yt" | "both"
LIVE_PLATFORM_OPTIONS = ["fb", "yt", "both"]
LIVE_DEFAULT_QUALITY = "720p"  # "720p" | "1080p" | "original"
LIVE_QUALITY_OPTIONS = ["720p", "1080p", "original"]
LIVE_DEFAULT_TEXT_MOTION = "roam"  # "roam" | "marquee" | "static"
LIVE_TEXT_MOTION_OPTIONS = ["roam", "marquee", "static"]
LIVE_DEFAULT_LOOP = True
LIVE_FB_RTMP_BASE = os.getenv("LIVE_FB_RTMP_BASE", "rtmps://live-api-s.facebook.com:443/rtmp/")
LIVE_YT_RTMP_BASE = os.getenv("LIVE_YT_RTMP_BASE", "rtmps://a.rtmps.youtube.com:443/live2/")

# ডাউনলোড ও আপলোডের জন্য সমান্তরাল সেশন ও পাইপলাইন সংখ্যা (সর্বোচ্চ ৪৮× সুপারফাস্ট ট্রান্সফার)
TRANSFER_SESSIONS = int(os.getenv("TRANSFER_SESSIONS", "12"))
TRANSFER_PIPELINES = int(os.getenv("TRANSFER_PIPELINES", "4"))
TRANSFER_WORKERS = int(os.getenv("TRANSFER_WORKERS", str(TRANSFER_SESSIONS * TRANSFER_PIPELINES)))


# ==========================================
# স্ট্যাটাস আপডেট ও ত্রি-মুখী সমান্তরাল কনকারেন্সি সেটিংস
# (ডাউনলোডিং + এডিটিং + আপলোডিং একসাথে চলবে)
# ==========================================

# টেলিগ্রাম FloodWait এড়াতে লাইভ মেসেজ এডিট করার বিরতি (সেকেন্ডে)
PROGRESS_UPDATE_INTERVAL = 2.5

# একসাথে সর্বোচ্চ কয়টি ডাউনলোড, এডিট ও আপলোড পাশাপাশি চলবে
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "4"))
MAX_CONCURRENT_EDITS = int(os.getenv("MAX_CONCURRENT_EDITS", "3"))
MAX_CONCURRENT_UPLOADS = int(os.getenv("MAX_CONCURRENT_UPLOADS", "2"))
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "8"))
