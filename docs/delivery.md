# 交付与审核

[Desktop checks](../.github/workflows/ci.yml) 汇总每个 PR 的检查结果，生成 `baseline`。要让 GitHub 阻止未通过检查的 PR 合并，管理员还需启用[分支规则](../.github/rulesets/)。

| 目的 | 配置位置 | 影响 |
| --- | --- | --- |
| 自动审查 PR | [ChatGPT 代码审查](https://chatgpt.com/settings/code-review) | Codex 阅读代码并在 PR 中反馈，不决定能否合并 |
| 测试失败时禁止合并 | [GitHub 分支规则](https://github.com/tracyxiong1/luma-desktop/settings/rules) | 保护 `main`，所有者也需要开 PR 并通过检查 |

## 每次提 PR

所有改动都通过 PR 进入 `main`，包括仓库所有者的改动。[贡献指南](../CONTRIBUTING.md#pull-requests)介绍分支和提交流程。[代码审查与合并](review.md)列出审查人、合并人、阻塞条件、复验方法和合入后的检查。

### 外部贡献与工作流审批

维护者先在 **Files changed** 中检查外部提交，特别留意工作流、依赖、构建脚本和测试入口。确认可以执行后，点击 **Approve and run**。这一步只允许运行检查。新增提交可能需要再次确认。详见 [GitHub 的 fork 工作流审批说明](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/approve-runs-from-forks)。

不要在个人 Devbox、带登录态的浏览器或自托管 runner 中直接运行未审核的代码。外部贡献者无需提供凭据，也无需取得上游仓库的写权限。

### 合并方式

默认由维护者核对最新的 `baseline`、人工批准和讨论后合并。启用分支规则并确认检查生效后，可对**单个 PR** 选择 [auto-merge](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/automatically-merging-a-pull-request)。GitHub 会等平台要求的检查和审批通过。外部 PR 由维护者审核后决定是否合并。所有者独自维护时，须自行核对并选择是否使用审批例外。

### Codex 辅助审查

Codex 在云端审查 PR 差异，通过 GitHub 集成写回意见。它与运行编译和桌面测试的 GitHub Actions 分开运行。

维护者可以直接在网页中设置，Devbox 无需安装审查服务或保存管理员凭据。

1. 打开[代码审查](https://chatgpt.com/settings/code-review)，在“代码仓库”中选择 GitHub，搜索 `tracyxiong1/luma-desktop`。
2. 点击仓库名进入“共享的代码仓库设置”。在上方的 **审查代码** 区域打开 **自动审查**。要覆盖其他贡献者，把开关下方第一行 **审查** 设为覆盖所有 PR（All PRs），下一行 **触发时机** 可选 **打开 PR 时**。保留“遵循个人偏好”时，是否自动审查取决于各自的设置。下方的安全审查有独立的触发条件。
3. 新建一条非草稿 PR，先不要手动请求审查。核对 Codex Review Summary 中的 Review trigger 和 Commit。`Manual request` 表示手动请求，无法证明自动审查生效。外部 fork 还需用贡献者的实际 PR 验证。

选择“打开 PR 时”后，若审查结束后又有新提交，维护者可在 PR 中评论 `@codex review` 补审。合并前核对审查结果对应的提交号。参见 [Codex 的 GitHub 集成说明](https://developers.openai.com/codex/integrations/github/)。

审查规则分别放在 [远程查看器](../remote/AGENTS.md)、[合成器](../crates/luma-compositor/AGENTS.md)、[脚本](../scripts/AGENTS.md)和 [CI](../.github/AGENTS.md) 目录。机器人意见供维护者判断。没有回复不表示通过，机器人也不计入人工批准人数。

## 管理员配置

请先把工作流合入 `main`，确认最新提交首次通过 `baseline`。配置只针对公开仓库 `tracyxiong1/luma-desktop`。两种方式任选一种，贡献者无需配置。

### 在 GitHub 网页配置

1. 下载 [main.json](../.github/rulesets/main.json) 和 [review.json](../.github/rulesets/review.json) 的原始文件。在 [Rulesets](https://github.com/tracyxiong1/luma-desktop/settings/rules) 选择 **New ruleset → Import a ruleset**。按顺序分别导入，逐项核对以下设置，确认每条都为 **Active** 且只匹配 `main`，再点 **Create**。参见 [GitHub 导入规则集说明](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository#importing-a-ruleset)。
2. 确认 **Luma main baseline** 要求 PR、解决所有讨论、分支最新且 GitHub Actions 的 `baseline` 通过，禁止强推和删除。此规则的豁免列表必须为空。**Luma maintainer review** 要求 1 份批准、新改动撤销旧批准，并要求指定代码所有者审核。只有仓库所有者可以通过 PR 豁免第二条。GitHub 按**执行合并的人**判断豁免，无法据此限定 PR 作者。所有者只应在自己提交、无人可以独立审批时使用。团队有稳定的第二位审核者后，可通过 PR 删除该例外，再同步线上规则。
3. 在 [Actions 设置](https://github.com/tracyxiong1/luma-desktop/settings/actions)要求所有外部贡献者的 fork 工作流先获批准。在 [General](https://github.com/tracyxiong1/luma-desktop/settings) 的 Pull Requests 中开启 Allow auto-merge。
4. 在下一条 PR 上核对规则和检查来源。验证文档 PR 跳过编译、桌面和安装检查，代码 PR 的 `baseline` 在其他任务完成前保持等待。误配时只编辑对应规则，保留其他保护。

### 用官方 GitHub CLI 配置

在可信的 `main` 检出目录运行。脚本复用本机已登录且有仓库管理权限的官方 GitHub CLI，可用 `--gh /path/to/gh` 指定路径。不要给工作流授予管理权限。第一条命令仅检查，缺失配置时以非零状态退出。

```sh
python3 -I .github/ci/repository-settings.py
python3 -I .github/ci/repository-settings.py --apply tracyxiong1/luma-desktop
python3 -I .github/ci/repository-settings.py
```

应用时仅创建缺失的规则、设置 fork 审批范围并开启按 PR 选择的自动合并，随后回读。已有同名规则冲突时停止，由管理员对照差异。部分操作失败时，先检查已经生效的部分，再重跑。仓库转移、改名或采用其他 CI 时，先核对所有者、目标分支和检查来源。

## 发行前

核对候选提交的完整托管回归，必要时手动触发 `Desktop checks`。在准备好本机桌面依赖、Chrome、Chromium 和 Playwright Firefox 的可信干净检出中，将 `PREVIOUS` 设为上一次交付的可信提交，运行以下命令。

```sh
LUMA_CI_BASE="$PREVIOUS" scripts/check-ci.sh --devbox
scripts/check-desktop-release.sh "$PREVIOUS"
```

在共享 Devbox 上，其他桌面测试应把临时会话写入所在工作树的 `.local/verification/`。Files 验证会检查原有桌面服务是否仍在运行。若本地 `result.json` 中的 `references_unchanged` 为 `false`，先对照 `references` 和 `references_after`，确认退出的是哪个进程。保留失败记录，排除并行测试干扰后再完整验证。不要把宿主输入法排除在检查之外。

发行检查在全新的私有目录中分别装配旧版本与当前 HEAD。它使用新版本实测跨浏览器交接、中文输入与 Codex 协作，再验证升级、网关重启、连接连续性和回滚。现有远程升级用例要求两版的远程运行时清单一致，清单变化时需单独验证迁移。记录两个提交和结论，保留私有日志供本机排障。任何一项失败或缺失均暂停交付。命令不会发布软件或切换日常桌面。

## 发布 Devbox 预览版

仅维护者在**上述发行检查全部通过后**，从已合入 `main` 的候选提交推送一个新的轻量标签。以下示例要求当前 HEAD 就是已验证的提交。更新版本时同步更新 README 和[安装指南](devbox.md)里的版本号。

```sh
git push origin HEAD:refs/tags/v0.1.0-preview.1
```

[Desktop checks](../.github/workflows/ci.yml) 会重新执行完整检查。预览标签使用干净的 Debian 12 构建环境，从锁定的源码构建 Qt，按标签提交打包。独立的无网络运行环境使用待发布文件实测安装和桌面。`baseline` 通过后，[发布任务](../.github/workflows/publish-devbox.yml) 在独立的 GitHub 托管 runner 上核对标签指向、`main` 祖先关系、同一次运行的产物和校验和。只有该任务取得发布所需的 `contents: write` 权限。它不检出源码或执行安装包。已存在的发行版不会被覆盖。

发布后用全新账号按预览说明实际下载、启动和重连。若有错误，保留原标签和检查记录，修复后使用新版本号。常规 PR 和 `main` 的安装检查使用测试版本号，可以复用校验过的 Qt 缓存。

要在本地重新构建和验证预览包，请用干净的单独 Git 克隆检出对应提交，准备 x86-64 Linux、Docker、Git 和 rustup，确保输出目录尚不存在。构建时会下载锁定的依赖。以下命令只在本地产出文件。

```sh
GITHUB_SHA=$(git rev-parse HEAD) GITHUB_REF=refs/tags/v0.1.0-preview.1 \
  bash .github/ci/package-devbox.sh v0.1.0-preview.1 "$PWD/.local/rebuild"
```

`.local/rebuild/assets` 包含安装器、启动器、桌面包、对应源文件和 `SHA256SUMS`。依赖清单和许可说明见[第三方组件](../THIRD_PARTY.md#devbox-preview-assets)。
