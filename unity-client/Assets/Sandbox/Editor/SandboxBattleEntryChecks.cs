using System;
using System.Reflection;
using UnityEditor;
using UnityEngine;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox.Editor
{
    /// <summary>内存UI夹具；无模型调用、无用户对局命令或数据库写入。</summary>
    public static class SandboxBattleEntryChecks
    {
        private const BindingFlags Private = BindingFlags.Instance | BindingFlags.NonPublic;
        private static int checks;
        private static void Check(bool condition, string message)
        {
            if (!condition) throw new InvalidOperationException("Battle entry: " + message);
            checks++;
        }
        private static void Set(object target, string name, object value) => target.GetType().GetField(name, Private).SetValue(target, value);
        private static object Call(object target, string name, params object[] args) => target.GetType().GetMethod(name, Private).Invoke(target, args);

        [MenuItem("穹图/战斗/验证模式选择和开局检查")]
        public static void Run()
        {
            checks = 0;
            var go = new GameObject("IsolatedBattleEntryChecks");
            try
            {
                var hud = go.AddComponent<SandboxHudController>();
                var client = go.AddComponent<SandboxServerClient>();
                var world = go.AddComponent<SandboxWorld>();
                var ring = new GameObject("IsolatedSelectionRing"); ring.transform.parent = go.transform;
                Set(world, "barracksSelectionRing", ring.AddComponent<LineRenderer>());
                var root = Resources.Load<VisualTreeAsset>("Sandbox/SandboxHud").CloneTree();
                Set(hud, "root", root); Set(hud, "world", world); Set(hud, "drawerContent", root.Q<ScrollView>("drawerContent"));
                Set(hud, "serverClient", client); Set(hud, "serverMode", true);
                var view = new SandboxServerView { role = "host", clock = new SandboxServerClock { phase = "preparing" },
                    context = new SandboxServerContext { context_token = "checked-head" } };
                typeof(SandboxServerClient).GetProperty("View").SetValue(client, view);
                typeof(SandboxServerClient).GetProperty("AuthorityView").SetValue(client, view);
                Check(Resources.Load<StyleSheet>("Sandbox/SandboxBattle") != null, "battle stylesheet loads");
                Call(hud, "InitializeBattleEntry"); Call(hud, "OpenBattleEntry");
                Check(root.Q("battleOverlay") != null, "battle button has a modal destination");
                Check(root.Q(className: "battle-panel").ClassListContains("battle-panel-compact"), "empty checks use compact layout");
                Check(root.Q("battleOverlay").ClassListContains("ui-blocker"), "modal blocks map input");
                Check(root.Q<Button>("battleModeAgent") != null && root.Q<Button>("battleModeManual") != null, "both modes exist");
                Check(root.Q<Button>("battleModeAgent").ClassListContains("battle-mode-selected"), "agent selected initially");
                Check(!root.Q<Toggle>("battleProbeAi").value, "paid calls default to no consent");
                Check(!root.Q<Button>("battleStartButton").enabledSelf, "start requires a completed check");
                Call(hud, "SelectBattleMode", "manual");
                Check(root.Q<Button>("battleModeManual").ClassListContains("battle-mode-selected"), "manual selection is visible");
                Check(!root.Q<Button>("battleModeAgent").ClassListContains("battle-mode-selected"), "selection is exclusive");
                Check(!client.HasPending && !client.Busy, "selecting modes sends no game or model command");
                Call(hud, "CheckBattleDependencies"); // Healthy=false：本地失败，不联网。
                Check(root.Q<Label>("battleCheckStatus").text.Contains("未发送检查"), "unready connection has an explicit error");
                typeof(SandboxServerClient).GetProperty("Healthy").SetValue(client, true);
                var result = new SandboxBattlePreflightResult { mode = "manual", ready = true, can_start = true, read_only = true,
                    context_token = "checked-head", preflight_token = "test-only",
                    checks = new[] {
                        new SandboxBattleDependencyCheck { name = "数据库", category = "core", status = "passed", message = "通过" },
                        new SandboxBattleDependencyCheck { name = "AI", category = "ai", status = "not_tested", message = "没有联网验证" },
                        new SandboxBattleDependencyCheck { name = "执行器", category = "core", status = "failed", message = "发布未通过" }
                    } };
                Call(hud, "CompleteBattleCheck", result, null);
                Check(root.Q<ScrollView>("battleChecks").contentContainer.childCount == 3, "all checks rendered");
                Check(root.Q<ScrollView>("battleChecks").contentContainer[0].Q<Label>().text.Contains("执行器"),
                    "required engine failure appears before optional model checks");
                Check(root.Query(className: "battle-check-warning").ToList().Count == 1, "only blocking failures are highlighted in manual mode");
                Check(root.Q<Label>("battleCheckStatus").text.Contains("开局条件未满足"), "core failure explains the block");
                Check(!root.Q<Button>("battleStartButton").enabledSelf, "failed core dependency blocks starting");
                result.checks[2].status = "passed";
                Call(hud, "CompleteBattleCheck", result, null);
                Check(root.Q<Button>("battleStartButton").enabledSelf, "manual mode opens with a current approval and no AI probe");
                view.context.context_token = "new-head";
                Call(hud, "RefreshBattleEntry");
                Check(!root.Q<Button>("battleStartButton").enabledSelf, "changed state revokes approval");
                Call(hud, "SelectBattleMode", "agent");
                result.mode = "agent";
                result.context_token = "new-head";
                Call(hud, "CompleteBattleCheck", result, null);
                Check(!root.Q<Button>("battleStartButton").enabledSelf, "agent mode requires the model test");
                Check(root.Q<Label>("battleCheckStatus").text.Contains("勾选模型测试"), "untested models explain the next action");
                result.checks[1].status = "passed";
                var probe = root.Q<Toggle>("battleProbeAi");
                probe.SetValueWithoutNotify(true);
                Call(hud, "CompleteBattleCheck", result, null);
                Check(root.Q<Button>("battleStartButton").enabledSelf, "successful agent check enables the start button");
                probe.SetValueWithoutNotify(false);
                Call(hud, "RefreshBattleEntry");
                Check(!root.Q<Button>("battleStartButton").enabledSelf, "changing check options clears approval");
                Call(hud, "CompleteBattleCheck", null, "后端暂未完成请求");
                Check(root.Q<Label>("battleCheckStatus").text == "后端暂未完成请求", "server errors stay in modal");
                Call(hud, "CloseBattleEntry");
                Check(root.Q("battleOverlay") == null, "close removes overlay");
                view.role = "blue"; Call(hud, "OpenBattleEntry");
                Check(root.Q<Button>("battleCheckButton").enabledSelf && root.Q<Button>("battleCheckButton").text == "切换到主持人",
                    "side can switch seats directly from the modal");
                Check(!root.Q<Toggle>("battleProbeAi").enabledSelf, "side cannot request model probes");
                Check(root.Q<Label>("battleCheckStatus").text.Contains("主持人"), "role requirement explained");
                view.role = "host";
                Call(hud, "RefreshBattleEntry");
                Check(root.Q<Button>("battleCheckButton").text == "检查开战依赖" && root.Q<Toggle>("battleProbeAi").enabledSelf,
                    "confirmed host connection enables a separate preflight action");
                Check(!client.HasPending && !client.Busy, "checks never send user game writes");
                CheckQueuedDeployment(client, view);
                view.fivepoint = new SandboxFivepointView { phase = "planning", control_mode = "manual" };
                Call(hud, "RefreshBattleEntry");
                Check(root.Q("battleOverlay") == null, "对局从其他入口开局时收起旧检查");
                Call(hud, "OpenBattleEntry");
                Check(root.Q("battleOverlay") == null && root.Q<Label>("feedbackLabel").text.Contains("本轮方案确认"),
                    "已开局的手动对局显示当前阶段");
                view.fivepoint.waiting_sides = new[] { "blue" };
                Call(hud, "RefreshFivepointPanel");
                var commandPanel = root.Q("manualCommandPanel");
                var hostActions = commandPanel.Q("manualHostActions");
                var commandForm = commandPanel.Q("manualCommandForm");
                var advance = commandPanel.Q<Button>("fivepointAdvance");
                var roundStatus = commandPanel.Q<Label>("pointGameStatus");
                var commandText = commandPanel.Q<TextField>("manualCommandText");
                Check(root.Q<Foldout>("manualOperations") == null, "手动对局移除详情与测试折叠区");
                Check(hostActions.style.display.value == DisplayStyle.Flex
                    && advance.parent == hostActions && !advance.enabledSelf && roundStatus.text.Contains("等待蓝方"),
                    "主持人能看到推进按钮及等待原因");
                Check(commandForm.style.display.value == DisplayStyle.None, "主持人面板隐藏阵营命令框");
                view.fivepoint.phase = "paused";
                view.fivepoint.waiting_sides = Array.Empty<string>();
                Call(hud, "RefreshFivepointPanel");
                Check(advance.enabledSelf && advance.text == "推进当前轮" && roundStatus.text.Contains("双方方案已就绪"),
                    "双方方案就绪后，面板首屏可推进本轮");
                view.fivepoint.round_job_status = "running";
                Call(hud, "RefreshFivepointPanel");
                Check(!advance.enabledSelf && advance.text == "正在计算本轮", "计算中显示状态并禁止重复推进");
                view.fivepoint.round_job_status = null;
                commandText.value = "无效指令";
                Call(hud, "SubmitManualCommand");
                Check(!commandPanel.Query<Label>().ToList().Exists(label => label.text.Contains("请输入单位点名")),
                    "主持人不能代阵营提交命令");
                view.role = "red";
                view.units = new[] {
                    new SandboxServerUnit { unit_id = "R-G01", unit_type = "ground", side = "red", durability = 1, position = new SandboxServerPosition() },
                    new SandboxServerUnit { unit_id = "R-U01", unit_type = "recon", side = "red", durability = 1, position = new SandboxServerPosition() },
                    new SandboxServerUnit { unit_id = "R-S01", unit_type = "support", side = "red", durability = 1, position = new SandboxServerPosition() },
                    new SandboxServerUnit { unit_id = "B-G01", unit_type = "ground", side = "blue", durability = 1, position = new SandboxServerPosition() }
                };
                Call(hud, "RefreshFivepointPanel");
                var selector = commandPanel.Q<DropdownField>("manualCommandUnit");
                Check(hostActions.style.display.value == DisplayStyle.None && commandForm.style.display.value == DisplayStyle.Flex,
                    "红方只能看到本方操作");
                Check(selector.choices.Count == 3 && !selector.choices.Contains("B-G01"), "下拉框只列本方出场单位");
                Check((string)Call(hud, "CommandUnitLabel", "R-S01") == "补给兵 · R-S01", "选择项显示兵种和编号");
                view.fivepoint.persistent_tasks = true;
                view.fivepoint.points = new[] { new SandboxFivepointPoint { point_id = "P-01" }, new SandboxFivepointPoint { point_id = "P-02" } };
                Call(hud, "RefreshFivepointPanel");
                var targetPoint = commandPanel.Q<DropdownField>("manualTargetPoint");
                var action = commandPanel.Q<DropdownField>("manualTaskAction");
                var receiver = commandPanel.Q<DropdownField>("manualSupportTarget");
                selector.value = "R-U01";
                // 离屏控件没有活动面板，显式运行下拉值变更回调使用的刷新逻辑。
                Call(hud, "RefreshManualTaskChoices");
                Check(action.choices.Contains("原地侦察") && !action.choices.Contains("补充能源"), "无人机显示专属任务");
                action.value = "原地侦察";
                Call(hud, "RefreshManualTaskChoices");
                Call(hud, "WriteManualTaskText");
                Check(commandText.value == "原地侦察" && targetPoint.style.display.value == DisplayStyle.None,
                    "无人机可选择无需坐标的侦察指令");
                selector.value = "R-S01";
                Call(hud, "RefreshManualTaskChoices");
                action.value = "补充能源";
                Call(hud, "RefreshManualTaskChoices");
                receiver.value = "R-G01";
                Call(hud, "WriteManualTaskText");
                Check(commandText.value == "补充能源 R-G01" && !receiver.choices.Contains("B-G01") && !receiver.choices.Contains("R-S01"),
                    "补给车只选择其他本方接收单位");
                commandText.value = "";
                selector.value = "R-G01";
                Call(hud, "RefreshManualTaskChoices");
                targetPoint.value = "P-01";
                Call(hud, "AddUnitDraft");
                selector.value = "R-S01";
                targetPoint.value = "P-02";
                Call(hud, "AddUnitDraft");
                var draftList = commandPanel.Q("unitDraftList");
                Check(draftList.childCount == 2 && draftList.Query<Label>().ToList().Exists(label => label.text.Contains("P-02")),
                    "选定不同单位和据点后，两条指令同时保留：" + string.Join("；", draftList.Query<Label>().ToList().ConvertAll(label => label.text)));
                view.fivepoint.step += 12;
                Call(hud, "RefreshFivepointPanel");
                Check(draftList.childCount == 2, "分钟刷新保留尚未提交的任务清单");
                targetPoint.value = "P-01";
                Call(hud, "AddUnitDraft");
                Check(draftList.childCount == 2 && !draftList.Query<Label>().ToList().Exists(label => label.text.Contains("P-02")),
                    "重新加入同一单位时只更新该单位");
                view.fivepoint.second = 60;
                view.fivepoint.unit_assignments = new[] { new SandboxUnitAssignment { unit_id = "R-G01",
                    task_text = "去 P-01", status_text = "已到达", effective_second = 0 } };
                view.fivepoint.pending_assignments = new[] { new SandboxUnitAssignment { unit_id = "R-S01",
                    task_text = "去 P-02", effective_second = 120 } };
                Call(hud, "ToggleStageTasks");
                var stageChoice = commandPanel.Q<DropdownField>("stageTaskSelect");
                var taskSummary = commandPanel.Q("stageTaskPanel").Q<Label>(className: "fivepoint-draft");
                Check(stageChoice.value.Contains("60–120") && taskSummary.text.Contains("P-01") && !taskSummary.text.Contains("P-02"),
                    "默认选择当前播放阶段并显示已下达的任务");
                stageChoice.SetValueWithoutNotify(stageChoice.choices[stageChoice.choices.Count - 1]);
                Call(hud, "RefreshFivepointPanel");
                Check(taskSummary.text.Contains("P-02") && taskSummary.text.Contains("待生效") && !taskSummary.text.Contains("P-01"),
                    "未来阶段单独显示已接收的待生效指令");
                stageChoice.SetValueWithoutNotify(stageChoice.choices[0]);
                Call(hud, "RefreshFivepointPanel");
                Check(taskSummary.text.Contains("P-01") && taskSummary.text.Contains("已到达"),
                    "已结束阶段显示该阶段末的任务快照");
                Call(hud, "ToggleStageTasks");
                view.fivepoint.second = 0;
                view.fivepoint.unit_assignments = null;
                view.fivepoint.pending_assignments = null;
                view.fivepoint.step -= 12;
                view.fivepoint.persistent_tasks = false;
                commandText.value = "无效指令";
                selector.value = "R-S01";
                Call(hud, "RefreshCommandUnits");
                Check(selector.value == "R-S01", "刷新保留手选执行者");
                view.units[2].in_barracks = true;
                Call(hud, "RefreshCommandUnits");
                Check(string.IsNullOrEmpty(selector.value) && !selector.choices.Contains("R-S01"), "入营后清除失效选择");
                Call(hud, "SubmitManualCommand");
                Check(commandPanel.Query<Label>().ToList().Exists(label => label.text.Contains("请输入单位点名")),
                    "阵营输入不支持的指令时显示可执行任务");
                view.fivepoint.second = 5;
                view.attack_events = new[] { new SandboxAttackEvent { event_id = "receipt-5", at = 5, amount = 3, hp_after = 97,
                    source = new SandboxAttackEndpoint { unit_id = "R-G01", position = new SandboxServerPosition() },
                    target = new SandboxAttackEndpoint { unit_id = "B-G01", position = new SandboxServerPosition() } } };
                Call(hud, "RefreshEncounterLog", view);
                Call(hud, "RefreshEncounterLog", view);
                var log = root.Q<Label>("pointEncounterLog");
                Check(log.text.Contains("R-G01 → B-G01") && log.text.Contains("97") && !log.text.Contains("\n"),
                    "首帧交战可查看，轮询同一帧不重复记录");
                view.role = "blue";
                view.attack_events = Array.Empty<SandboxAttackEvent>();
                Call(hud, "RefreshEncounterLog", view);
                Check(log.text.Contains("尚未收到交战记录"),
                    "切换席位后清除原席位的交战记录");
                var playback = new SandboxFivepointPlayback();
                playback.Reset("first");
                playback.ObservePlayback(10, true, true, false);
                playback.ObservePlayback(13, true, false, true);
                playback.ObservePlayback(18, false, false, false);
                playback.ObservePlayback(38, true, true, false);
                playback.ObservePlayback(40, true, false, false);
                Check(playback.FirstMovingTraceSeconds == 3, "首次移动按实际等待时间记录");
                Check(playback.WaitingSeconds == 5 && playback.LongestWait == 3, "累计和最长停顿排除暂停时间");
                playback.Reset("restored");
                Check(playback.WaitingSeconds == 0 && playback.FirstMovingTraceSeconds < 0, "恢复分支清空上一段观看统计");
                CheckFivepointPlaybackSelection();
                CheckSeatPlayback(client);
                Debug.Log("[BattleEntryChecks] PASS " + checks + " checks; no network or user game writes");
            }
            finally { UnityEngine.Object.DestroyImmediate(go); }
        }

        /// <summary>验证只可选已完成轮次，以及倍率只调整本地动画段的时长。</summary>
        private static void CheckFivepointPlaybackSelection()
        {
            var view = new SandboxServerView { context = new SandboxServerContext { branch_id = "playback-check" },
                fivepoint = new SandboxFivepointView { step = 31 } };
            Check(SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 2, out int start) && start == 12
                && !SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 3, out _), "只允许跳到已结算轮次");
            view.fivepoint.playback_origin_step = 17;
            Check(SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 2, out int restored) && restored == 17
                && !SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 1, out _), "恢复分支只能选有帧的轮次");
            view.fivepoint.result = new SandboxFivepointResult { reason = "finished" };
            Check(SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 3, out int terminal) && terminal == 24
                && !SandboxFivepointPlayback.TryRoundStart(view.fivepoint, 4, out _), "提前终局可播放已实际结算的末段");
            var playback = new SandboxFivepointPlayback();
            playback.Reset(view.context.branch_id, restored);
            Check(playback.SelectSpeed(2) && !playback.SelectSpeed(3), "只接受支持的观看倍率");
            Check(playback.TargetStep(view, 10, 24) == 17 && playback.Rate == 2 && playback.TargetStep(view, 12.49, 24) == 17,
                "两倍播放不提前透出下一帧");
            playback.SelectSpeed(.5);
            Check(playback.TargetStep(view, 12.5, 24) == 18 && playback.Rate == 2, "当前动画段按原倍率完成");
            playback.ConfirmFrame(view.context.branch_id, 18);
            Check(playback.TargetStep(view, 12.5, 24) == 18 && playback.Rate == .5
                && playback.TargetStep(view, 22.5, 24) == 19, "下一段动画采用新倍率");
        }

        /// <summary>从已有观看记录切换三个席位，验证续播、旧数据迁移及分支隔离。</summary>
        /// <param name="client">离线测试客户端。</param>
        private static void CheckSeatPlayback(SandboxServerClient client)
        {
            var view = new SandboxServerView { role = "red",
                context = new SandboxServerContext { game_id = Guid.NewGuid().ToString(), branch_id = "original" },
                fivepoint = new SandboxFivepointView { persistent_tasks = true, step = 48 } };
            string key = $"fivepoint.played.{view.context.game_id}.original";
            try
            {
                PlayerPrefs.SetInt(key + ".blue", 18);
                Call(client, "ResetFivepointPlayback", view);
                Check(client.PlaybackTiming.PlayedStep == 18, "首次升级恢复看过的第90秒");
                client.PlaybackTiming.TargetStep(view, 0, 24);
                int next = client.PlaybackTiming.TargetStep(view, 5, 24);
                client.PlaybackTiming.ConfirmFrame(view.context.branch_id, next);
                foreach (string role in new[] { "blue", "host", "red" })
                {
                    // 自动接入和绑定会话各清理一次连接。
                    Call(client, "ResetFivepointPlayback", (object)null);
                    Call(client, "ResetFivepointPlayback", (object)null);
                    view.role = role;
                    Call(client, "ResetFivepointPlayback", view);
                    Check(client.PlaybackTiming.PlayedStep == 19, "切换到" + role + "后保留第95秒");
                }
                Call(client, "ResetFivepointPlayback", (object)null);
                view.context.branch_id = "restored";
                view.fivepoint.playback_origin_step = 12;
                Call(client, "ResetFivepointPlayback", view);
                Check(client.PlaybackTiming.PlayedStep == 12, "恢复分支从自身第60秒开始");
            }
            finally { PlayerPrefs.DeleteKey(key + ".blue"); }
        }

        /// <summary>验证轮询和回执占用连接时保留落点，并防止跨分支补交。</summary>
        /// <param name="client">内存客户端。</param>
        /// <param name="view">隔离的准备阶段视图。</param>
        private static void CheckQueuedDeployment(SandboxServerClient client, SandboxServerView view)
        {
            var queued = (System.Collections.IList)typeof(SandboxServerClient)
                .GetField("deploymentQueue", Private).GetValue(client);
            var busy = typeof(SandboxServerClient).GetProperty("Busy");
            view.context.branch_id = "deployment-check";
            busy.SetValue(client, true);
            var camp = new SandboxServerBarracks { side = "red", unit_type = "support" };
            client.SubmitDeployment("place_barracks", camp.side, camp.unit_type, camp);
            var revised = new SandboxServerBarracks { side = camp.side, unit_type = camp.unit_type,
                position = new SandboxServerPosition { x = "12", y = "24" } };
            client.SubmitDeployment("place_barracks", revised.side, revised.unit_type, revised);
            Check(queued.Count == 1 && queued[0].Equals((client.ConnectionGeneration, view.context.branch_id,
                "place_barracks", revised.side, revised.unit_type, (object)revised)), "轮询期间保留同一兵营的最后一个落点");
            var spawn = new SandboxServerBarracksSpawn { side = "red", unit_type = "support", quantity = 2 };
            client.SubmitDeployment("spawn_from_barracks", spawn.side, spawn.unit_type, spawn);
            client.SubmitDeployment("spawn_from_barracks", spawn.side, spawn.unit_type, spawn);
            Check(queued.Count == 2, "放置和出兵按序排队，重复点击出兵不会累加数量");
            busy.SetValue(client, false);
            Set(client, "pendingBody", "test");
            Check(!(bool)Call(client, "SubmitNextDeployment") && queued.Count == 2, "旧回执未确定时不发送下一项");
            Set(client, "pendingBody", null);
            view.context.branch_id = null;
            Call(client, "SubmitNextDeployment");
            Call(client, "SubmitNextDeployment");
            Check(queued.Count == 0 && !client.HasPending, "分支变更时清除旧落点且不发送命令");
        }
    }
}
