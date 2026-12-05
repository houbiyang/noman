using System.Linq;
using UnityEngine;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox
{
    public sealed partial class SandboxHudController
    {
        private VisualElement battleOverlay, battlePanel;
        private ScrollView battleChecks;
        private Label battleStatus;
        private Button battleCheckButton, battleAgentButton, battleManualButton, battleStartButton, battleCloseButton;
        private Toggle battleProbeAi;
        private string battleMode = "agent";
        private string battleSeat;
        private int battleGeneration;
        private bool battleChecking, battleStarting;
        private bool battleCheckedWithProbe;
        private SandboxBattlePreflightResult battleApproval;

        private void InitializeBattleEntry()
        {
            root.styleSheets.Add(Resources.Load<StyleSheet>("Sandbox/SandboxBattle"));
            BindButton("battleAction", OpenBattleEntry);
        }

        /// <summary>打开当前五点准备局的模式选择及开局检查面板。</summary>
        private void OpenBattleEntry()
        {
            if (settingsOverlay != null) { RequestCloseSettings(OpenBattleEntry); return; }
            if (battleOverlay != null) { CloseBattleEntry(); return; }
            if (ShowStartedBattleStatus()) return;
            ClosePanel(); CloseArmy(); CancelArmyCommand(); PausePlayback();
            battleGeneration++; battleChecking = false; battleApproval = null;
            battleOverlay = new VisualElement { name = "battleOverlay" };
            battleOverlay.AddToClassList("settings-backdrop"); battleOverlay.AddToClassList("ui-blocker");
            root.Add(battleOverlay);
            battlePanel = SettingsGroup(battleOverlay, "battle-panel");
            var panel = battlePanel;
            var header = SettingsGroup(panel, "settings-header");
            var heading = SettingsGroup(header, "settings-heading");
            AddText(heading, "穹图 / 战斗测试", "settings-eyebrow");
            AddText(heading, "选择对抗模式", "settings-title");
            AddText(heading, "一轮60仿真秒 · 最多60轮 · 检查不会改动现有对局", "settings-header-description");
            battleCloseButton = AddButton(header, "×", CloseBattleEntry, "settings-close");
            battleCloseButton.name = "closeBattleEntry";
            var modes = SettingsGroup(panel, "battle-modes");
            battleAgentButton = AddButton(modes, "Agent 对抗\n红蓝智能体按同一轮边界规划", () => SelectBattleMode("agent"), "battle-mode");
            battleAgentButton.name = "battleModeAgent";
            battleManualButton = AddButton(modes, "人工模式\n单单位持续任务", () => SelectBattleMode("manual"), "battle-mode");
            battleManualButton.name = "battleModeManual";
            var content = SettingsGroup(panel, "battle-content");
            battleStatus = AddText(content, "", "settings-note"); battleStatus.name = "battleCheckStatus";
            battleProbeAi = new Toggle("测试双方已启用模型接口（可能计费，不自动重试）") { value = false, name = "battleProbeAi" };
            battleProbeAi.AddToClassList("settings-field"); content.Add(battleProbeAi);
            battleProbeAi.RegisterValueChangedCallback(change => { ResetBattleCheck(); RefreshBattleEntry(); });
            battleChecks = new ScrollView(ScrollViewMode.Vertical) { name = "battleChecks" };
            battleChecks.AddToClassList("battle-checks"); content.Add(battleChecks);
            var footer = SettingsGroup(panel, "settings-footer");
            AddText(footer, "开战将锁定双方初始编制、地图版本和本局对抗模式。", "settings-footer-copy");
            battleCheckButton = AddButton(footer, "检查开战依赖", HandleBattleCheckButton, "settings-secondary");
            battleCheckButton.name = "battleCheckButton";
            battleStartButton = AddButton(footer, "开始战斗", StartBattle, "settings-primary");
            battleStartButton.name = "battleStartButton";
            battleSeat = serverClient?.View?.role;
            SelectBattleMode(battleMode);
            (battleMode == "agent" ? battleAgentButton : battleManualButton).Focus();
        }

        private void SelectBattleMode(string mode)
        {
            if (battleChecking || battleStarting || (mode != "agent" && mode != "manual")) return;
            if (battleMode != mode) battleProbeAi.SetValueWithoutNotify(false);
            battleMode = mode;
            battleAgentButton.EnableInClassList("battle-mode-selected", mode == "agent");
            battleManualButton.EnableInClassList("battle-mode-selected", mode == "manual");
            ResetBattleCheck();
            RefreshBattleEntry();
        }

        /// <summary>检查选项改变后撤销本地凭证，并说明该模式的检查条件。</summary>
        private void ResetBattleCheck()
        {
            battleApproval = null;
            battleChecks.Clear();
            battlePanel.AddToClassList("battle-panel-compact");
            battleStatus.text = !serverMode ? "离线预览不能执行后端检查；请先连接本机服务。"
                : battleSeat == null ? "正在等待席位连接。"
                : battleSeat != "host" ? "开战检查由主持人执行，可在下方切换席位。"
                : battleMode == "manual" ? "可直接检查开局条件。手动对局不需要模型测试。"
                : battleProbeAi.value ? "检查时会请求双方模型。通过后可开始 Agent 对抗。" : "可先检查本地依赖。开始 Agent 对抗前，请勾选模型测试并检查。";
        }

        /// <summary>已冻结的五点对局直接显示当前状态，并收起过期的准备局检查。</summary>
        /// <returns>已显示对局状态时返回真。</returns>
        private bool ShowStartedBattleStatus()
        {
            var current = serverClient?.AuthorityView?.fivepoint;
            if (!serverMode || battleStarting || current == null) return false;
            if (battleOverlay != null) CloseBattleEntry();
            Notify(current.phase == "finished" ? "本局已结束，可在设置的历史记录中开始新对局。"
                : current.phase == "planning" && current.control_mode == "manual" ? "本局已开局，当前正在等待本轮方案确认。"
                : "本局已开局，可在沙盘查看当前进度。");
            return true;
        }

        /// <summary>依据当前连接和权威对局状态更新开局按钮。</summary>
        private void RefreshBattleEntry()
        {
            if (battleOverlay == null || ShowStartedBattleStatus()) return;
            if (battleSeat != serverClient?.View?.role)
            {
                battleSeat = serverClient?.View?.role;
                battleGeneration++;
                battleChecking = false;
                battleProbeAi.SetValueWithoutNotify(false);
                ResetBattleCheck();
            }
            var view = serverClient?.AuthorityView;
            if (battleApproval != null && (view?.context?.context_token != battleApproval.context_token
                || battleProbeAi.value != battleCheckedWithProbe))
            {
                battleApproval = null;
                battleStatus.text = "开战检查条件已变化，请重新检查。";
            }
            bool idle = !battleChecking && !battleStarting;
            bool host = serverMode && serverClient?.View?.role == "host";
            bool canSend = host && serverClient.Healthy && !serverClient.Busy && !serverClient.HasPending;
            bool checkingReceipt = battleStarting && serverClient.IsCheckingCommandReceipt;
            bool side = serverMode && (battleSeat == "red" || battleSeat == "blue");
            battleCheckButton.text = checkingReceipt ? "按原请求重试开局" : side ? "切换到主持人" : battleChecking ? "正在检查…" : "检查开战依赖";
            battleCheckButton.SetEnabled(checkingReceipt ? !serverClient.Busy : idle && (canSend || (side && !serverClient.Busy && !serverClient.HasPending)));
            battleStartButton.SetEnabled(idle && canSend && battleApproval != null);
            battleAgentButton.SetEnabled(idle); battleManualButton.SetEnabled(idle); battleProbeAi.SetEnabled(idle && host);
            battleCloseButton.SetEnabled(!battleStarting);
            if (checkingReceipt)
                battleStatus.text = "开局结果待核对，正在查询原请求。";
        }

        /// <summary>阵营席位先切换至主持人，主持人单独点击才会发送检查。</summary>
        private void HandleBattleCheckButton()
        {
            if (battleSeat == "red" || battleSeat == "blue")
            {
                if (serverMode && !battleStarting && !battleChecking) ChangeRole(SandboxRole.Host);
                return;
            }
            CheckBattleDependencies();
        }

        private void CheckBattleDependencies()
        {
            if (battleStarting && serverClient.IsCheckingCommandReceipt)
            {
                serverClient.RetryPending();
                return;
            }
            if (battleChecking || battleStarting || battleOverlay == null) return;
            int generation = battleGeneration;
            battleChecking = true; battleApproval = null;
            RefreshBattleEntry();
            battleStatus.text = "正在检查后端、数据库、规则与地图；不会启动或推进对局…";
            bool sent = serverClient != null && serverClient.CheckBattle(battleMode, battleProbeAi.value, (result, error) =>
            {
                if (generation != battleGeneration || battleOverlay == null) return;
                CompleteBattleCheck(result, error);
            });
            if (!sent) CompleteBattleCheck(null, "后端未就绪、正在同步或有命令待核对；未发送检查，请稍后手动重试。");
        }

        private void CompleteBattleCheck(SandboxBattlePreflightResult result, string error)
        {
            battleChecking = false;
            battleApproval = null;
            battleChecks.Clear();
            if (error != null || result?.checks == null || !result.read_only || result.mode != battleMode)
            {
                battlePanel.AddToClassList("battle-panel-compact");
                battleStatus.text = error ?? "开战检查结果无效；未启动战斗。";
                RefreshBattleEntry();
                return;
            }
            var orderedChecks = result.checks.Where(item => item != null).OrderByDescending(IsBattleBlocker).ToArray();
            battlePanel.EnableInClassList("battle-panel-compact", orderedChecks.Length == 0);
            battleChecks.scrollOffset = Vector2.zero;
            foreach (var item in orderedChecks)
            {
                string state = item.status == "passed" ? "通过" : item.status == "not_required" ? "不需要" : item.status == "not_tested" ? "未测试" : "未通过";
                var row = SettingsGroup(battleChecks, "battle-check");
                row.EnableInClassList("battle-check-warning", IsBattleBlocker(item));
                AddText(row, state + "  ·  " + item.name, "battle-check-title");
                AddText(row, item.message, "settings-note");
            }
            var blocker = orderedChecks.FirstOrDefault(IsBattleBlocker);
            bool checksPassed = blocker == null && orderedChecks.Length == result.checks.Length
                && orderedChecks.Any(item => item.category == "core");
            if (checksPassed && (battleMode == "manual" || battleProbeAi.value)
                && result.ready && result.can_start && !string.IsNullOrEmpty(result.preflight_token)
                && !string.IsNullOrEmpty(result.context_token))
            {
                battleCheckedWithProbe = battleProbeAi.value;
                battleApproval = result;
            }
            battleStatus.text = battleApproval != null ? "开战依赖已通过，可以开始战斗。"
                : blocker?.category == "ai" && blocker.status == "not_tested" && !battleProbeAi.value ? "模型尚未测试。请勾选模型测试，再点击检查开战依赖。"
                : battleMode == "agent" && result.manual_fallback_available ? "模型检查未通过。可切换人工模式并重新检查。"
                : blocker != null ? "开局条件未满足 · " + blocker.name + "：" + blocker.message
                : "检查完成。当前开局条件未满足，请核对下方检查结果。";
            RefreshBattleEntry();
        }

        /// <summary>判断检查项是否会阻止当前模式开局。</summary>
        /// <param name="item">后端返回的依赖检查项。</param>
        /// <returns>当前模式需要处理此项时返回真。</returns>
        private bool IsBattleBlocker(SandboxBattleDependencyCheck item)
            => item.status != "passed" && !(item.category == "ai" && (battleMode == "manual" || item.status == "not_required"));

        /// <summary>以已检查的同一状态提交开局，由服务器确认后再切换面板。</summary>
        private void StartBattle()
        {
            RefreshBattleEntry();
            if (battleOverlay == null || !battleStartButton.enabledSelf) return;
            var basis = serverClient.AuthorityView.context;
            var input = new SandboxBattleStartInput { control_mode = battleMode == "agent" ? "auto" : "manual",
                preflight_token = battleApproval.preflight_token, persistent_tasks = battleMode != "agent" };
            battleStarting = true; battleApproval = null;
            battleStatus.text = "正在锁定本局配置并开始战斗…";
            RefreshBattleEntry();
            SendServerCommand("enable_fivepoint", input, basis);
        }

        /// <summary>处理此面板发起的开局回执，Agent 对抗进入现有连续运行流程。</summary>
        /// <param name="succeeded">后端是否确认开局成功。</param>
        private void CompleteBattleStart(bool succeeded)
        {
            if (!battleStarting) return;
            battleStarting = false;
            if (succeeded)
            {
                CloseBattleEntry();
                if (serverClient.FivepointAutomatic != (battleMode == "agent")) serverClient.ToggleFivepointAutomatic();
                Notify(battleMode == "agent" ? "Agent 对抗已开始，正在准备首轮。" : "人工对局已就绪，选择本方单位即可下达持续任务。");
                return;
            }
            battleStatus.text = (serverClient.LastCommandError ?? "开局请求未成功。") + " 请重新检查开战依赖。";
            RefreshBattleEntry();
        }

        private void CloseBattleEntry()
        {
            if (battleStarting) return;
            battleGeneration++; battleChecking = false; battleApproval = null;
            battleOverlay?.RemoveFromHierarchy(); battleOverlay = null;
            root?.Q<Button>("battleAction")?.Focus();
        }
    }
}
