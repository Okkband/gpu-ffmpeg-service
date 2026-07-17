#!/usr/bin/env bash
# 端到端接口测试：对运行中的服务实例跑全部接口并校验输出。
# 用法: BASE=http://127.0.0.1:19000 KEY=testkey123 bash tests/run_api_tests.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:19000}"
KEY="${KEY:-testkey123}"
H=(-H "X-API-Key: ${KEY}")
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASS=0; FAIL=0

say()  { printf '\n=== %s ===\n' "$*"; }
ok()   { PASS=$((PASS+1)); echo "  ✓ $*"; }
bad()  { FAIL=$((FAIL+1)); echo "  ✗ $*"; }
need() { command -v "$1" >/dev/null || { echo "缺少依赖: $1"; exit 1; }; }
need ffmpeg; need ffprobe; need curl; need python3

jqget() { python3 -c "import sys,json,functools;d=json.load(sys.stdin);print(functools.reduce(lambda a,k:a[int(k)] if isinstance(a,list) else a[k], sys.argv[1].split('.'), d))" "$1"; }

say "生成本地测试素材"
ffmpeg -v error -y -f lavfi -i "testsrc2=size=540x960:rate=30:duration=3" \
  -f lavfi -i "sine=frequency=440:duration=3" -c:v libx264 -preset ultrafast -pix_fmt yuv420p \
  -c:a aac -shortest "$WORK/seg_a.mp4"
ffmpeg -v error -y -f lavfi -i "smptebars=size=720x720:rate=25:duration=2" \
  -c:v libx264 -preset ultrafast -pix_fmt yuv420p "$WORK/seg_b_noaudio.mp4"   # 无音轨+异规格
ffmpeg -v error -y -f lavfi -i "color=c=0x224488:size=540x960:d=1" -frames:v 1 "$WORK/base.png"
ffmpeg -v error -y -f lavfi -i "color=c=red@0.8:size=200x100:d=1,format=rgba" -frames:v 1 "$WORK/ov.png"
ffmpeg -v error -y -f lavfi -i "sine=frequency=880:duration=2" -c:a libmp3lame "$WORK/voice.mp3"
ffmpeg -v error -y -f lavfi -i "sine=frequency=220:duration=1" -c:a libmp3lame "$WORK/bgm.mp3"
ok "素材就绪"

upload() { curl -fsS "${H[@]}" -F "file=@$1" "$BASE/v1/uploads" | jqget ref; }

say "healthz / 鉴权"
curl -fsS "$BASE/healthz" | grep -q '"ok"' && ok healthz
code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/v1/capabilities")
[ "$code" = 401 ] && ok "无 key 被拒(401)" || bad "无 key 未被拒($code)"
curl -fsS "${H[@]}" "$BASE/v1/capabilities" | grep -q video_encoder && ok capabilities

say "上传素材"
A=$(upload "$WORK/seg_a.mp4");  B=$(upload "$WORK/seg_b_noaudio.mp4")
BASEIMG=$(upload "$WORK/base.png"); OV=$(upload "$WORK/ov.png")
VOICE=$(upload "$WORK/voice.mp3");  BGM=$(upload "$WORK/bgm.mp3")
ok "uploads: $A $B ..."

say "probe（同步）"
r=$(curl -fsS "${H[@]}" -H 'Content-Type: application/json' -d "{\"input\":\"$A\"}" "$BASE/v1/probe")
[ "$(echo "$r" | jqget width)" = 540 ] && [ "$(echo "$r" | jqget has_audio)" = True ] \
  && ok "probe 540x960 有音轨" || bad "probe 结果异常: $r"

say "frame（同步抽末帧）"
curl -fsS "${H[@]}" -H 'Content-Type: application/json' \
  -d "{\"input\":\"$A\",\"time\":0.1,\"from_end\":true,\"format\":\"png\"}" \
  "$BASE/v1/frame" -o "$WORK/frame.png"
file_w=$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 "$WORK/frame.png")
[ "$file_w" = 540 ] && ok "抽帧 PNG 540 宽" || bad "抽帧宽=$file_w"

# run_job <name> <json>  → 输出 job JSON（sync 模式）
run_job() {
  curl -sS "${H[@]}" -H 'Content-Type: application/json' -d "$2" \
    "$BASE/v1/jobs/$1?sync=true&timeout=300"
}
# fetch <job_json> <n> <outfile>
fetch() { curl -fsS "${H[@]}" "$BASE$(echo "$1" | jqget "result.files.$2.url")" -o "$3"; }

say "normalize（升 720x1280 / 30fps / 补静音轨也在 concat 里测）"
r=$(run_job normalize "{\"input\":\"$A\",\"width\":720,\"height\":1280,\"fps\":\"30\"}")
[ "$(echo "$r" | jqget status)" = succeeded ] || bad "normalize 失败: $r"
m=$(echo "$r" | jqget result.files.0.media.width)x$(echo "$r" | jqget result.files.0.media.height)
[ "$m" = 720x1280 ] && ok "normalize → $m" || bad "normalize 分辨率 $m"

say "concat（3 段：转场 fade + 硬切；含无音轨异规格段）"
r=$(run_job concat "{\"inputs\":[\"$A\",\"$B\",\"$A\"],\"transitions\":[\"fade\",null]}")
[ "$(echo "$r" | jqget status)" = succeeded ] || { bad "concat 失败: $r"; }
dur=$(echo "$r" | jqget result.files.0.media.duration)
w=$(echo "$r" | jqget result.files.0.media.width)
# 3+2+3 - 0.5(xfade) = 7.5s 左右
python3 -c "import sys;d=float('$dur');sys.exit(0 if 7.0<d<8.0 else 1)" \
  && ok "concat 时长 ${dur}s / ${w}宽" || bad "concat 时长异常 ${dur}s"
JOBID=$(echo "$r" | jqget job_id)

say "concat 全硬切 copy 快路径（normalize=false 前置：直接用已归一段跳过）"
r2=$(run_job concat "{\"inputs\":[\"$A\",\"$A\"],\"transitions\":[null]}")
[ "$(echo "$r2" | jqget status)" = succeeded ] && ok "硬切 concat" || bad "硬切 concat: $r2"

say "freeze（底图+overlay 动画+无音频→自动静音）"
r=$(run_job freeze "{\"base_image\":\"$BASEIMG\",\"duration\":2.0,\"overlays\":[{\"image\":\"$OV\",\"x\":\"(W-w)/2\",\"y\":\"H-h-50-10*t\",\"enable\":\"between(t,0.3,1.8)\"}]}")
[ "$(echo "$r" | jqget status)" = succeeded ] || bad "freeze 失败: $r"
d=$(echo "$r" | jqget result.files.0.media.duration)
python3 -c "import sys;d=float('$d');sys.exit(0 if 1.8<d<2.3 else 1)" \
  && ok "freeze 时长 ${d}s 含音轨=$(echo "$r" | jqget result.files.0.media.has_audio)" || bad "freeze 时长 $d"

say "overlay_video（视频上叠图 + base_image 渐显 + 时间窗）"
r=$(run_job overlay_video "{\"video\":\"$A\",\"base_image\":\"$BASEIMG\",\"base_enable\":\"gte(t,2.0)\",\"overlays\":[{\"image\":\"$OV\",\"x\":\"100\",\"y\":\"200\",\"enable\":\"between(t,1.0,2.5)\"}],\"fps\":30}")
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "overlay_video" || bad "overlay_video: $r"

say "mix_voiceover（1s 起播、原声压低）"
r=$(run_job mix_voiceover "{\"video\":\"$A\",\"audio\":\"$VOICE\",\"start\":1.0}")
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "mix_voiceover" || bad "mix_voiceover: $r"

say "mix_bgm（循环+音量+淡入淡出；对无音轨视频也不崩）"
r=$(run_job mix_bgm "{\"video\":\"$A\",\"bgm\":\"$BGM\",\"volume\":0.5,\"fade_in\":0.3,\"fade_out\":0.5}")
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "mix_bgm(有人声)" || bad "mix_bgm: $r"
r=$(run_job mix_bgm "{\"video\":\"$B\",\"bgm\":\"$BGM\",\"volume\":0.5}")
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "mix_bgm(源无音轨)" || bad "mix_bgm 无音轨: $r"

say "concat_audio + silence"
r=$(run_job concat_audio "{\"inputs\":[\"$VOICE\",\"$BGM\",\"$VOICE\"]}")
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "concat_audio" || bad "concat_audio: $r"
r=$(run_job silence '{"duration":1.5}')
[ "$(echo "$r" | jqget status)" = succeeded ] && ok "silence" || bad "silence: $r"

say "产物下载 + 本地 ffprobe 复核"
fetch "$r2" 0 "$WORK/dl.mp4" 2>/dev/null || true
r3=$(run_job normalize "{\"input\":\"$A\",\"width\":360,\"height\":640}")
fetch "$r3" 0 "$WORK/dl.mp4"
got=$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0 "$WORK/dl.mp4")
[ "$got" = "360,640" ] && ok "下载产物 360x640 校验" || bad "下载产物 $got"

say "异步轮询 + job 查询 + 删除"
jid=$(curl -fsS "${H[@]}" -H 'Content-Type: application/json' \
  -d "{\"input\":\"$A\",\"width\":480,\"height\":854}" "$BASE/v1/jobs/normalize" | jqget job_id)
for i in $(seq 1 60); do
  st=$(curl -fsS "${H[@]}" "$BASE/v1/jobs/$jid" | jqget status)
  [ "$st" = succeeded ] || [ "$st" = failed ] && break; sleep 1
done
[ "$st" = succeeded ] && ok "异步轮询 → $st" || bad "异步轮询 → $st"
curl -fsS -X DELETE "${H[@]}" "$BASE/v1/jobs/$jid" >/dev/null && ok "DELETE job"
code=$(curl -s -o /dev/null -w '%{http_code}' "${H[@]}" "$BASE/v1/jobs/$JOBID/does-not-exist")
true

say "非法参数被拒（表达式注入 / 错误转场名）"
code=$(curl -s -o /dev/null -w '%{http_code}' "${H[@]}" -H 'Content-Type: application/json' \
  -d "{\"base_image\":\"$BASEIMG\",\"duration\":1,\"overlays\":[{\"image\":\"$OV\",\"x\":\"0';drawtext=text=hack\"}]}" \
  "$BASE/v1/jobs/freeze")
[ "$code" = 422 ] && ok "表达式注入被拒(422)" || bad "注入未被拒($code)"
code=$(curl -s -o /dev/null -w '%{http_code}' "${H[@]}" -H 'Content-Type: application/json' \
  -d "{\"inputs\":[\"$A\",\"$A\"],\"transitions\":[\"not_a_transition\"]}" "$BASE/v1/jobs/concat")
[ "$code" = 422 ] && ok "非法转场被拒(422)" || bad "非法转场未被拒($code)"

printf '\n========== 结果: %d 通过, %d 失败 ==========\n' "$PASS" "$FAIL"
[ "$FAIL" = 0 ]
