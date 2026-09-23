# 上游同步

本仓库保留官方 Git 历史，使用两个长期分支：

- `main` 只跟踪 `78/xiaozhi-esp32`；
- `product` 保存 Bilibili 音频播放修改和发布历史。

本地远端约定：

```text
origin    https://github.com/zhangdfly/xiaozhi-esp32-bilibili.git
upstream  https://github.com/78/xiaozhi-esp32.git
```

禁止向 `upstream` 推送。

## 同步流程

先快进本地和 fork 的 `main`：

```powershell
git switch main
git fetch upstream
git merge --ff-only upstream/main
git push origin main
```

再把新的官方基线合入发布分支：

```powershell
git switch product
git merge --no-ff main
```

解决冲突后，至少执行：

```powershell
git diff --check
python -m unittest discover -s scripts\tests -v
clang-format --dry-run -Werror <changed-cpp-files>
```

涉及核心、音频、协议、Kconfig 或 CMake 时，还要使用 ESP-IDF 6.1 构建功能关闭和开启的代表性板型。验证通过后再推送：

```powershell
git push origin product
```

## 历史规则

- 已推送或已用于发布的 `product` 只合并上游，不 rebase，不强推。
- 尚未共享的短期功能分支可以 rebase 到最新 `product`。
- 上游同步和产品功能修改使用不同提交，便于定位冲突和回归。
- 同步后更新 [Bilibili 音频播放固件](bilibili-audio.md) 中的已验证基线和测试结果。
