#!/bin/sh
# tesla-allinone payload agent  (lives at LBA 131072; loader runs: dd skip=131072 count=16 | setsid sh)
# Finds the payload on this USB device, extracts it to /home/tesla/allinone and launches
# bootstrap.sh detached.  Log: /home/tesla/allinone.log
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
D="${D:-$0}"
[ -b "$D" ] || D=/dev/sda
W=/home/tesla/allinone
LOG=/home/tesla/allinone.log
mkdir -p "$W"
HDR=$(dd if="$D" bs=512 skip=131584 count=1 2>/dev/null | tr -d '\0')
BYTES=$(echo "$HDR" | sed -n 's/^PAYLOAD=//p' | tr -dc '0-9')
[ -n "$BYTES" ] || BYTES=0
echo "$(date) [agent] D=$D payload_bytes=$BYTES" >> "$LOG"
if [ "$BYTES" -gt 0 ]; then
  SECT=$(( (BYTES + 511) / 512 ))
  dd if="$D" bs=512 skip=131585 count="$SECT" 2>/dev/null | tar -xzf - -C "$W" 2>>"$LOG"
  echo "$(date) [agent] extract rc=$? to $W" >> "$LOG"
fi
# 可选：token 扇区（LBA 131088，512B 明文）——安卓/桌面制作器可写入独立 token；空则走内置/随机
TOK=$(dd if="$D" bs=512 skip=131088 count=1 2>/dev/null | tr -dc 'A-Za-z0-9_-' | cut -c1-64)
if [ -n "$TOK" ]; then
  mkdir -p "$W/remote"
  printf '%s\n' "$TOK" > "$W/remote/token"
  echo "$(date) [agent] token from sector" >> "$LOG"
fi
# 可选：opts 扇区（LBA 131583，512B 明文：MODE=full;APPS="...";ADDSOURCE=1;FSD=1）—— 安卓制作器写入
OPTS=$(dd if="$D" bs=512 skip=131583 count=1 2>/dev/null | tr -d '\0')
if [ -n "$OPTS" ]; then
  printf '%s\n' "$OPTS" > "$W/opts"
  echo "$(date) [agent] opts from sector: $OPTS" >> "$LOG"
fi
if [ -f "$W/bootstrap.sh" ]; then
  chmod 755 "$W/bootstrap.sh" 2>/dev/null
  setsid /bin/sh "$W/bootstrap.sh" >/dev/null 2>&1 </dev/null &
  echo "$(date) [agent] bootstrap launched" >> "$LOG"
fi
exit 0
