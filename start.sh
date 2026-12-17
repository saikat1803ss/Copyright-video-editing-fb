#!/usr/bin/env bash
set -e

echo "=========================================="
echo "  টেলিগ্রাম ভিডিও এডিটিং বট সেটআপ ও রান"
echo "=========================================="

mkdir -p downloads outputs assets

# ১. পরিবেশ শনাক্ত করা (Termux বনাম Linux)
if [ -n "$TERMUX_VERSION" ] || command -v pkg >/dev/null 2>&1; then
  echo "📱 Termux পরিবেশ শনাক্ত হয়েছে..."
  pkg update -y
  pkg install -y python ffmpeg libraqm harfbuzz fribidi clang libjpeg-turbo freetype curl
  PYTHON_BIN="python"
  pip install --upgrade pip
  pip install -r requirements.txt
else
  echo "🐧 Linux পরিবেশ শনাক্ত হয়েছে..."
  SUDO=""
  if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  fi
  if command -v apt-get >/dev/null 2>&1 && { [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; }; then
    $SUDO apt-get update -y
    $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" python3 python3-pip python3-venv ffmpeg libraqm0 libharfbuzz0b libfribidi0 curl
  fi
  if [ ! -d "venv" ]; then
    python3 -m venv venv
  fi
  # shellcheck disable=SC1091
  source venv/bin/activate
  PYTHON_BIN="python3"
  pip install --upgrade pip
  pip install -r requirements.txt
fi

# ২. বাংলা ফন্ট না থাকলে অটোমেটিক Noto Sans Bengali Bold ডাউনলোড করা
if [ ! -f "assets/font.ttf" ]; then
  echo "🔤 assets/font.ttf পাওয়া যায়নি — Noto Sans Bengali Bold ডাউনলোড হচ্ছে..."
  curl -L -o assets/font.ttf "https://github.com/google/fonts/raw/main/ofl/notosansbengali/NotoSansBengali%5Bwdth%2Cwght%5D.ttf" || true
  if [ -f "assets/font.ttf" ]; then
    echo "✅ বাংলা ফন্ট assets/font.ttf সেভ হয়েছে!"
  else
    echo "⚠️ ফন্ট অটো-ডাউনলোড ব্যর্থ হয়েছে। অনুগ্রহ করে নিজে একটি Unicode বাংলা .ttf ফন্ট assets/font.ttf নামে রাখুন।"
  fi
fi

# ৩. PNG ওভারলে ফাইল আছে কিনা চেক করা
if [ ! -f "assets/left_overlay.png" ]; then
  echo "⚠️ সতর্কতা: assets/left_overlay.png ফাইলটি এখনো রাখা হয়নি!"
fi
if [ ! -f "assets/right_overlay.png" ]; then
  echo "⚠️ সতর্কতা: assets/right_overlay.png ফাইলটি এখনো রাখা হয়নি!"
fi

# ৪. libraqm সাপোর্ট যাচাই
$PYTHON_BIN -c "from PIL import features; print('🔤 Pillow libraqm সাপোর্ট:', features.check('raqm'))" || true

echo "🚀 বট চালু হচ্ছে..."
exec $PYTHON_BIN bot.py
