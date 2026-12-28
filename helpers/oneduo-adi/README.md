# oneduo-adi

一键签登录 Apple ID 时，用它在用户自己的电脑上生成设备身份。它是独立程序，由 `plumesign` 启动，通过标准输入输出一行一个 JSON 通信。不联网，不接触账号和密码。

- 本程序按 GPL-2.0 发布（见 `LICENSE`），因为它静态链接了 [Unicorn](https://www.unicorn-engine.org/) 2.1.5（GPL-2.0）。仓库其余部分仍是 MIT。
- `adi-core/` 来自 [sacca97/os-findmy-e](https://github.com/sacca97/os-findmy-e) 的 `374d83854f657a7fdca45f813387d99d491db0e2`（MIT，见 `adi-core/LICENSE`）。改动：去掉 C 接口、JNI 和命令行入口，固定 Unicorn 版本。
- 苹果的 CoreADI 不在仓库里，也不适用这里的许可。Windows 安装包打包时由 `py/packaging/fetch_coreadi.py` 从苹果官网取来放进去；Mac 版在首次登录时由 `plumesign` 从苹果官网下载。两种情况使用前都核对 SHA-256。

编译：`cargo build --release`（需要 cmake 和 libclang）。

## 通信格式

| 请求 | 回复 |
|---|---|
| `{"op":"open","library":路径,"host_uuid":b64,"files":[[名字,b64]]}` | `{"ok":true}` |
| `{"op":"headers"}` | `mid`、`otp`、`routing`、`files` |
| `{"op":"begin","spim":b64}` | `cpim`、`session` |
| `{"op":"finish","session":数字,"ptm":b64,"tk":b64,"routing":数字}` | `files` |

出错时回 `{"ok":false,"error":原因}`，还没开通时原因是 `not_provisioned`。
