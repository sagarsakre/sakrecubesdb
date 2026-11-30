#!/usr/bin/env bash
set -euo pipefail

echo "============================================================"
echo "🚀 Sakrecubes Mac Ingestion Worker — One-Command Setup"
echo "============================================================"

REPO_URL="https://github.com/sagarsakre/sakrecubesdb.git"
DEFAULT_DIR="$HOME/sakrecubesdb"
CURRENT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"

# If run from inside an existing clone (e.g., .../app/scripts), use that repo
if [[ -n "$CURRENT_SCRIPT_DIR" && -f "$CURRENT_SCRIPT_DIR/queue_manager.py" ]]; then
  APP_DIR="$(cd "$CURRENT_SCRIPT_DIR/.." && pwd)"
else
  APP_DIR="$DEFAULT_DIR"
fi

echo "📁 Target directory: $APP_DIR"

# 1. Ensure Homebrew
if ! command -v brew >/dev/null 2>&1; then
  echo "🍺 Installing Homebrew..."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || /usr/local/bin/brew shellenv 2>/dev/null || true)"
fi

# 2. Ensure dependencies: python3, ffmpeg, yt-dlp, git
for pkg in python3 ffmpeg yt-dlp git; do
  if ! command -v "$pkg" >/dev/null 2>&1; then
    echo "📦 Installing $pkg via Homebrew..."
    brew install "$pkg"
  else
    echo "✅ $pkg already installed ($(command -v "$pkg"))"
  fi
done

# 3. Clone or update repo
if [[ -d "$APP_DIR/.git" ]]; then
  echo "🔄 Updating existing repository in $APP_DIR..."
  git -C "$APP_DIR" pull --ff-only || true
else
  echo "📥 Cloning repository into $APP_DIR..."
  git clone "$REPO_URL" "$APP_DIR"
fi

# 4. Install Python dependencies (boto3)
PYTHON_BIN="$(command -v python3)"
if ! "$PYTHON_BIN" -c "import boto3" >/dev/null 2>&1; then
  echo "🐍 Installing boto3..."
  "$PYTHON_BIN" -m pip install --user --break-system-packages boto3 || "$PYTHON_BIN" -m pip install --user boto3
else
  echo "✅ boto3 already installed"
fi

# 5. Ensure .env exists
ENV_FILE="$APP_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  echo ""
  echo "🔑 Cloudflare R2 credentials (.env) not found."
  read -r -p "Enter R2_ENDPOINT: " R2_ENDPOINT </dev/tty
  read -r -p "Enter R2_ACCESS_KEY_ID: " R2_ACCESS_KEY_ID </dev/tty
  read -r -s -p "Enter R2_SECRET_ACCESS_KEY: " R2_SECRET_ACCESS_KEY </dev/tty
  echo ""
  read -r -p "Enter R2_BUCKET [sakrecubesdb-assets]: " R2_BUCKET </dev/tty
  R2_BUCKET="${R2_BUCKET:-sakrecubesdb-assets}"

  cat > "$ENV_FILE" <<EOF
R2_ENDPOINT=$R2_ENDPOINT
R2_ACCESS_KEY_ID=$R2_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY=$R2_SECRET_ACCESS_KEY
R2_BUCKET=$R2_BUCKET
EOF
  chmod 600 "$ENV_FILE"
  echo "✅ Saved $ENV_FILE"
else
  echo "✅ Found existing $ENV_FILE"
fi

# 6. Install macOS LaunchAgent
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/com.sakrecubes.worker.plist"
LOG_DIR="$APP_DIR/logs"
mkdir -p "$PLIST_DIR" "$LOG_DIR"

HOST_SLUG="$(scutil --get LocalHostName 2>/dev/null || hostname -s | tr '[:upper:]' '[:lower:]')"
HOST_SLUG="$(echo "$HOST_SLUG" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]/-/g')"
PATH_VAL="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.sakrecubes.worker</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$APP_DIR/scripts/queue_manager.py</string>
    <string>worker</string>
    <string>--worker-name</string>
    <string>$HOST_SLUG</string>
    <string>--worker-role</string>
    <string>laptop</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$APP_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$PATH_VAL</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/worker_stdout.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/worker_stderr.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
launchctl kickstart -k "gui/$(id -u)/com.sakrecubes.worker" 2>/dev/null || true

echo "============================================================"
echo "✅ Mac Worker '$HOST_SLUG' installed and running!"
echo "   Logs: $LOG_DIR/worker_stdout.log"
echo "============================================================"
