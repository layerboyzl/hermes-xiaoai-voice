#!/bin/sh
# /data/init.sh —— 音箱 open-xiaoai client 守护自愈（rc.local 挂接，开机自启）
# busybox 无 nohup/setsid；/etc 只读（crontab/init.d 写不了）；/data(ubifs) 可写。
CLIENT_BIN=/data/open-xiaoai/client
SERVER_ADDRESS=$(cat /data/open-xiaoai/server.txt)
while true; do
  "$CLIENT_BIN" "$SERVER_ADDRESS" >/dev/null 2>&1
  sleep 5
done
