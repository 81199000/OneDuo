#!/bin/zsh
# 编本机设备身份组件 oneduo-adi（helpers/oneduo-adi，独立程序，GPL-2.0）
#   ./packaging/build_adi.sh mac    → target/universal/oneduo-adi（Apple 芯片 + Intel）
#   ./packaging/build_adi.sh win    → target/x86_64-pc-windows-gnu/release/oneduo-adi.exe
# 需要 cmake、libclang（Xcode 自带）；win 另需 Homebrew 的 mingw-w64
set -e
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MODE=${1:?用法：build_adi.sh mac|win}
export ONETAP_RUST_TARGET=$MODE
source "$ROOT/py/packaging/rust_remap.sh"
cd "$ROOT/helpers/oneduo-adi"
# Unicorn 是 C 代码，rust_remap.sh 管不到，它的报错信息里会带源码路径，同样换掉用户目录
export CFLAGS="-ffile-prefix-map=$HOME=/home"
if [[ $MODE == mac ]]; then
  export MACOSX_DEPLOYMENT_TARGET=11.0
  cargo build --release --locked --target aarch64-apple-darwin
  # Unicorn 判断目标芯片时不带架构参数，在 Apple 芯片上编 Intel 版会认成 arm64，一运行就崩：给它一个固定 x86_64 的 cc
  CC64="$PWD/target/cc-x86_64"
  print -r -- '#!/bin/sh
exec /usr/bin/cc -arch x86_64 "$@"' > "$CC64"; chmod +x "$CC64"
  CC_x86_64_apple_darwin="$CC64" cargo build --release --locked --target x86_64-apple-darwin
  grep -q "define HOST_X86_64" target/x86_64-apple-darwin/release/build/unicorn-engine-sys-*/out/build/config-host.h || { echo "❌ Intel 版 Unicorn 的目标芯片不对"; exit 1; }
  mkdir -p "$ROOT/target/universal"
  lipo -create target/{aarch64,x86_64}-apple-darwin/release/oneduo-adi -output "$ROOT/target/universal/oneduo-adi"
else
  T=x86_64-pc-windows-gnu
  INC=$(dirname "$(find -L "$(brew --prefix mingw-w64)" -name inttypes.h -path '*x86_64*' | head -1)")
  export BINDGEN_EXTRA_CLANG_ARGS="-I$INC"
  # 链接器优先选动态版 pthread：单独放一份静态库排在最前面，让它只能选静态的。
  # Rust 自己也带了一份 winpthread，会重名；内容相同，取第一份
  LIB="$PWD/target/static-pthread"; mkdir -p "$LIB"
  cp "$(x86_64-w64-mingw32-gcc -print-file-name=libpthread.a)" "$LIB/libpthread.a"
  S=$'\x1f'
  export CARGO_ENCODED_RUSTFLAGS="$CARGO_ENCODED_RUSTFLAGS${S}-L${S}native=$LIB${S}-C${S}link-arg=-Wl,--allow-multiple-definition"
  cargo build --release --locked --target $T
  # 用户电脑上没有 mingw 的运行库，依赖了就打不开
  if x86_64-w64-mingw32-objdump -p target/$T/release/oneduo-adi.exe | grep -iE 'DLL Name: lib(winpthread|gcc|stdc)'; then
    echo "❌ oneduo-adi.exe 还依赖 mingw 的运行库"; exit 1
  fi
  mkdir -p "$ROOT/target/$T/release"
  cp target/$T/release/oneduo-adi.exe "$ROOT/target/$T/release/"
fi
OUT=$([[ $MODE == mac ]] && echo "$ROOT/target/universal/oneduo-adi" || echo "$ROOT/target/$T/release/oneduo-adi.exe")
if LC_ALL=C grep -aq "$HOME" "$OUT"; then echo "❌ oneduo-adi 里带了本机路径"; exit 1; fi
if [[ $MODE == win ]]; then python3 "$ROOT/py/packaging/fetch_coreadi.py"; fi   # 苹果组件只随 Windows 包带
echo "✅ oneduo-adi（$MODE）"
