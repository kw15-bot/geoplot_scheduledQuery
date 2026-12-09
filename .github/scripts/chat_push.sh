#!/usr/bin/env bash
# qwen-chat.yml の共通手順: 暗号化した返事($RUNNER_TEMP/reply.json.enc)を chat ブランチの chat/$REQ.json.enc に push する。
# 7日より前の返事は消す(ファイル名の先頭が UTC の日時)。
set -euo pipefail
git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
W="$RUNNER_TEMP/chatbr"
if git fetch -q origin chat; then
  git worktree add -q -B chat "$W" FETCH_HEAD
else
  git worktree add -q --detach "$W" HEAD
  git -C "$W" switch -q --orphan chat
fi
cd "$W"
mkdir -p chat
cp "$RUNNER_TEMP/reply.json.enc" "chat/$REQ.json.enc"
old=$(date -u -d '7 days ago' +%Y%m%d)
for f in chat/*.json.enc; do
  n=$(basename "$f")
  if [ "${n:0:8}" \< "$old" ]; then git rm -q "$f" 2>/dev/null || rm -f "$f"; fi
done
git add -A chat
git commit -q -m "chat $REQ [skip ci]"
for i in 1 2 3 4 5; do
  git push -q origin HEAD:chat && exit 0
  git pull -q --rebase origin chat || git rebase --abort 2>/dev/null || true
  sleep $((i * 3))
done
exit 1
