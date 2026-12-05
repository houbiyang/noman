using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using UnityEngine;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox
{
    public sealed partial class SandboxHudController
    {
        private VisualElement fivepointPanel;
        private ScrollView fivepointContent;
        private Label fivepointSummary;
        private ScrollView agentCard;
        private Label agentSeat, agentTime, agentScore, agentPoints, agentStatus, agentDispatch;
        private Foldout agentRecord;
        private TextField agentJson;
        private Button agentRun, agentRetry;
#if UNITY_WEBGL && !UNITY_EDITOR
        private string browserAgentState;
        private string browserAgentHistoryKey;
        [System.Runtime.InteropServices.DllImport("__Internal")]
        private static extern int QiongtuAgentBoard(string receiver, string state);

        [Serializable]
        private sealed class BrowserAgentState
        {
            public string seat, branch, status, action;
            public bool action_ready;
            public bool playback_ready, playback_seeking;
            public int first_playable_round, last_playable_round, playback_revision;
            public double playback_speed;
            public SandboxFivepointView frame;
            public SandboxRoundCalculation[] calculations;
            public SandboxAttackEvent[] attacks;
            public SandboxAgentBoardUnit[] units;
        }

        [Serializable]
        private sealed class SandboxAgentBoardUnit
        {
            public string unit_id, unit_type, name;
        }

        /// <summary>把当前席位的播放数据交给网页版调度台。</summary>
        /// <param name="frame">当前正在播放的五点状态，传入空值时关闭调度台。</param>
        /// <param name="current">用于判断主持人操作是否可用的最新状态。</param>
        /// <returns>网页调度台已接管当前帧时为真。</returns>
        private bool PublishBrowserAgentBoard(SandboxFivepointView frame, SandboxFivepointView current)
        {
            string state = "";
            if (frame != null && settingsOverlay == null && activePanel == null && armyOverlay == null &&
                modalAction == null && connectionOverlay == null && battleOverlay == null && recordedOverlay == null)
            {
                var view = serverClient.View;
                state = JsonUtility.ToJson(new BrowserAgentState {
                    seat = view.role, branch = view.context?.branch_id, status = agentStatus.text,
                    action = view.role != "host" || current == null || current.phase == "finished" ? "" :
                        current.phase == "technical_pause" ? "retry-plan" :
                        current.round_job_status == "failed" ? "retry-round" :
                        serverClient.FivepointAutomatic ? "stop" : "run",
                    action_ready = serverClient.AuthorityView?.role == "host" && serverClient.Healthy &&
                        !serverClient.Busy && !serverClient.HasPending,
                    playback_ready = serverClient.Healthy,
                    playback_seeking = serverClient.FivepointSeekPending,
                    first_playable_round = (current?.playback_origin_step ?? 0) / 12 + 1,
                    last_playable_round = SandboxFivepointPlayback.LastPlayableRound(current),
                    playback_revision = serverClient.FivepointSeekRevision,
                    playback_speed = serverClient.PlaybackTiming.SelectedSpeed,
                    frame = frame, calculations = current?.round_calculations, attacks = view.attack_events,
                    units = (view.units ?? Array.Empty<SandboxServerUnit>()).Where(unit => unit.side == view.role)
                        .Select(unit => new SandboxAgentBoardUnit { unit_id = unit.unit_id, unit_type = unit.unit_type, name = unit.name }).ToArray()
                });
            }
            if (browserAgentState != state)
            {
                if (QiongtuAgentBoard(gameObject.name, state) == 0) return false;
                browserAgentState = state;
            }
            if (string.IsNullOrEmpty(state)) browserAgentHistoryKey = null;
            else if (serverClient.Healthy && (serverClient.View.role == "red" || serverClient.View.role == "blue"))
            {
                var view = serverClient.View;
                string branch = view.context?.branch_id;
                string historyKey = $"{branch}:{view.role}:{current?.step / 12}:{current?.planning_completed}";
                if (browserAgentHistoryKey != historyKey)
                {
                    browserAgentHistoryKey = historyKey;
                    serverClient.ReadAgentBoardHistory(branch);
                }
            }
            return frame != null;
        }

        /// <summary>处理网页调度台的观看操作和经席位校验的主持人操作。</summary>
        /// <param name="action">网页传回的操作及所选轮次或倍率。</param>
        public void ReceiveAgentBoardAction(string action)
        {
            if (string.IsNullOrEmpty(action)) return;
            const string roundPrefix = "play-round:";
            const string speedPrefix = "play-speed:";
            if (action.StartsWith(roundPrefix, StringComparison.Ordinal))
            {
                if (int.TryParse(action.Substring(roundPrefix.Length), System.Globalization.NumberStyles.None,
                    System.Globalization.CultureInfo.InvariantCulture, out int round)) serverClient?.SeekFivepointRound(round);
                return;
            }
            if (action.StartsWith(speedPrefix, StringComparison.Ordinal))
            {
                if (double.TryParse(action.Substring(speedPrefix.Length), System.Globalization.NumberStyles.AllowDecimalPoint,
                    System.Globalization.CultureInfo.InvariantCulture, out double speed)) serverClient?.SetFivepointPlaybackSpeed(speed);
                return;
            }
            var current = serverClient?.AuthorityView?.fivepoint;
            if (current?.control_mode != "auto" || current.phase == "finished" ||
                serverClient.AuthorityView.role != "host" || serverClient.View?.role != "host" ||
                !serverClient.Healthy || serverClient.Busy || serverClient.HasPending) return;
            if (action == "retry-plan" && current.phase == "technical_pause")
                serverClient.Command("retry_fivepoint_planning");
            else if (action == "retry-round" && current.phase != "technical_pause" && current.round_job_status == "failed")
                serverClient.ProduceFivepointRound();
            else if (current.phase != "technical_pause" && current.round_job_status != "failed" &&
                ((action == "run" && !serverClient.FivepointAutomatic) || (action == "stop" && serverClient.FivepointAutomatic)))
                serverClient.ToggleFivepointAutomatic();
        }
#endif
        private Button fivepointPlanning, fivepointAdvance, fivepointRetry;
        private Button fivepointAdopt, fivepointReject;
        private Button fivepointAutomatic;
        private Button fivepointEnableManual, fivepointEnableAuto;
        private VisualElement manualCommandPanel, manualHostActions, manualCommandForm;
        private TextField manualCommandText;
        private DropdownField manualCommandUnit;
        private DropdownField manualTargetPoint;
        private DropdownField manualTaskAction, manualSupportTarget;
        private string taskEditorUnit;
        private Label manualCommandHint;
        private VisualElement unitDraftList;
        private Button addUnitDraft;
        private bool submittingUnitDraft;
        private Label manualCommandResult;
        private Label manualRoundTitle, pointGameStatus, pointGameScore, pointDraftSummary;
        private Button stageTaskButton;
        private VisualElement stageTaskPanel;
        private DropdownField stageTaskSelect;
        private Label stageTaskSummary;
        private SandboxFivepointView stageTaskFrame;
        private bool stageTasksOpen, stageTaskLoading, stageTaskFailed;
        private readonly Dictionary<string, string> pointDraft = new Dictionary<string, string>();
        private int pointDraftStep = -1;
        private Button cancelPointTask;
        private Button pointPlanSubmit;
        private Label encounterLog;
        private Foldout encounters;
        private readonly SandboxAttackCursor encounterCursor = new SandboxAttackCursor();
        private readonly List<SandboxAttackEvent> recentEncounters = new List<SandboxAttackEvent>();
        private bool pointGameSending;
        private Button manualCommandSubmit;
        private Button testToggle, testSubmit, movementNoticeButton;
        private VisualElement testForm, fivepointDetails, warehouseTestControls;
        private Foldout detailsToggle;
        private Foldout rollCallFoldout;
        private TextField testInstruction;
        private Button selectedTestButton;
        private const string DeliveryTestTitle = "补给兵补给测试";
        private const string RelayTestTitle = "协同测试";
        private VisualElement relayForm;
        private DropdownField relayPoint;
        private Label relayStatus;
        private VisualElement deliveryForm;
        private Button deliverySubmit;
        private Label deliveryResult;
        private Foldout fieldReceiptFoldout;
        private Label fieldReceiptText;
        private VisualElement preparationSupplyForm;
        private DropdownField preparationSupplySource, preparationSupplyTarget;
        private Button preparationSupplySubmit, preparationSupplyReplay;
        private Label preparationSupplyStatus, preparationSupplyReceipt;
        private bool waitingPreparationSupply;
        private bool deliveryRunning;
        private TextField testTask;
        private Label testStatus;
        private bool testOpen, testRunning;
        private string testUnitId, testBranch;
        private int testGeneration = -1;
        private Foldout preparationMovement;
        private Foldout receiptTest;
        private DropdownField receiptUnit, receiptPartner;
        private Button receiptSubmit;
        private Label receiptStatus;
        private string receiptPulseUnit;
        private float receiptPulseStarted;
        private const float ReceiptPulseSeconds = 4f;
        private DropdownField preparationUnit;
        private TextField preparationDestination;
        private Button preparationMoveSubmit, preparationMoveRetry;
        private Label preparationMoveStatus;
        private Label movementStageNotice, preparationTestNotice, movementPreviewHint;
        private string submittedPreparationUnit, submittedPreparationPlace, submittedPreparationRoute;
        private bool waitingPreparationMove, preparationMovementPlaying;

#if UNITY_WEBGL && !UNITY_EDITOR
        private TextField browserTestInput;

        [System.Runtime.InteropServices.DllImport("__Internal")]
        private static extern void QiongtuEditTestDraft(string receiver, string label, string draft, int limit);

        [System.Runtime.InteropServices.DllImport("__Internal")]
        private static extern void QiongtuCloseTestDraft();

        /// <summary>把浏览器输入法确认的中文草稿写回当前测试框。</summary>
        /// <param name="draft">浏览器原生文本框中的完整草稿。</param>
        [UnityEngine.Scripting.Preserve]
        public void ReceiveTestDraft(string draft)
        {
            if (browserTestInput != null && SameTestSeat(testGeneration, testBranch)
                && ((browserTestInput == testInstruction && testOpen)
                    || (browserTestInput == manualCommandText && ManualCommandSide)
                    || (browserTestInput == preparationDestination && preparationMovement.value && IsPreparationSide(serverClient.View))))
                browserTestInput.value = draft;
            browserTestInput = null;
        }
#endif

        /// <summary>网页版使用原生多行编辑框承接输入法，其他客户端使用面板输入框。</summary>
        /// <param name="field">当前要编辑的测试输入框。</param>
        private void EditTestDraft(TextField field)
        {
#if UNITY_WEBGL && !UNITY_EDITOR
            browserTestInput = field;
            QiongtuEditTestDraft(gameObject.name, field.label, field.value, field.maxLength);
#else
            field.Focus();
#endif
        }

        private bool ManualCommandSide => serverClient?.AuthorityView?.fivepoint?.control_mode == "manual"
            && serverClient.AuthorityView.fivepoint.phase != "finished"
            && (serverClient.View?.role == "red" || serverClient.View?.role == "blue");

        /// <summary>建立手动对局的状态区，并分别放置主持人和红蓝席位的操作。</summary>
        private void BuildManualCommandPanel()
        {
            manualCommandPanel = new VisualElement { name = "manualCommandPanel" };
            fivepointContent.Add(manualCommandPanel);
            manualRoundTitle = AddText(manualCommandPanel, "手动对局", "fivepoint-round-title");
            var roundCard = new VisualElement { name = "manualRoundStatus" };
            roundCard.AddToClassList("fivepoint-round-card");
            manualCommandPanel.Add(roundCard);
            pointGameStatus = AddText(roundCard, "", "fivepoint-round-status");
            pointGameStatus.name = "pointGameStatus";
            pointGameScore = AddText(roundCard, "", "fivepoint-round-score");
            stageTaskButton = AddButton(roundCard, "阶段任务", ToggleStageTasks);
            stageTaskButton.name = "stageTaskButton";
            stageTaskPanel = new VisualElement { name = "stageTaskPanel" };
            roundCard.Add(stageTaskPanel);
            stageTaskSelect = new DropdownField("查看阶段") { name = "stageTaskSelect" };
            stageTaskSelect.AddToClassList("field");
            stageTaskPanel.Add(stageTaskSelect);
            stageTaskSummary = AddText(stageTaskPanel, "", "fivepoint-draft");
            stageTaskSelect.RegisterValueChangedCallback(_ =>
            {
                stageTaskFailed = false;
                RefreshFivepointPanel();
            });

            manualHostActions = new VisualElement { name = "manualHostActions" };
            manualCommandPanel.Add(manualHostActions);
            var seatButtons = new VisualElement();
            seatButtons.AddToClassList("fivepoint-seats");
            manualHostActions.Add(seatButtons);
            AddButton(seatButtons, "进入红方席位", () => ChangeRole(SandboxRole.Red), "fivepoint-red-seat");
            AddButton(seatButtons, "进入蓝方席位", () => ChangeRole(SandboxRole.Blue));

            manualCommandForm = new VisualElement { name = "manualCommandForm" };
            manualCommandPanel.Add(manualCommandForm);
            manualCommandUnit = new DropdownField("执行单位") { name = "manualCommandUnit" };
            manualCommandUnit.AddToClassList("field");
            manualCommandUnit.formatListItemCallback = CommandUnitLabel;
            manualCommandUnit.formatSelectedValueCallback = CommandUnitLabel;
            manualCommandForm.Add(manualCommandUnit);
            manualCommandUnit.RegisterValueChangedCallback(_ => RefreshManualTaskChoices());
            manualTaskAction = new DropdownField("任务动作") { name = "manualTaskAction" };
            manualTaskAction.AddToClassList("field");
            manualTaskAction.RegisterValueChangedCallback(_ =>
            {
                manualTargetPoint.SetValueWithoutNotify(null);
                manualSupportTarget.SetValueWithoutNotify(null);
                RefreshManualTaskChoices();
                WriteManualTaskText();
            });
            manualCommandForm.Add(manualTaskAction);
            manualTargetPoint = new DropdownField("快捷选点") { name = "manualTargetPoint" };
            manualTargetPoint.AddToClassList("field");
            manualTargetPoint.formatSelectedValueCallback = point => string.IsNullOrEmpty(point) ? "请选择地图据点" : point;
            manualTargetPoint.RegisterValueChangedCallback(_ => WriteManualTaskText());
            manualCommandForm.Add(manualTargetPoint);
            manualSupportTarget = new DropdownField("补给对象") { name = "manualSupportTarget" };
            manualSupportTarget.AddToClassList("field");
            manualSupportTarget.formatListItemCallback = CommandUnitLabel;
            manualSupportTarget.formatSelectedValueCallback = identity => string.IsNullOrEmpty(identity) ? "请选择本方单位" : CommandUnitLabel(identity);
            manualSupportTarget.RegisterValueChangedCallback(_ => WriteManualTaskText());
            manualCommandForm.Add(manualSupportTarget);
            manualCommandText = new TextField("本方指令") { name = "manualCommandText", multiline = true, maxLength = 300 };
            manualCommandText.AddToClassList("field");
            manualCommandForm.Add(manualCommandText);
#if UNITY_WEBGL && !UNITY_EDITOR
            manualCommandText.isReadOnly = true;
            manualCommandText.RegisterCallback<ClickEvent>(click => EditTestDraft(manualCommandText));
            manualCommandText.RegisterCallback<NavigationSubmitEvent>(submit => EditTestDraft(manualCommandText));
#endif
            manualCommandHint = AddText(manualCommandForm, "", "fivepoint-round-score");
            var entryActions = new VisualElement();
            entryActions.AddToClassList("fivepoint-seats");
            manualCommandForm.Add(entryActions);
            addUnitDraft = AddButton(entryActions, "加入任务清单", AddUnitDraft);
            manualCommandSubmit = AddButton(entryActions, "录入指令", SubmitManualCommand);
            unitDraftList = new VisualElement { name = "unitDraftList" };
            manualCommandForm.Add(unitDraftList);
            pointPlanSubmit = AddButton(manualCommandForm, "提交本方本轮方案", SubmitPointPlan, "primary-button");
            cancelPointTask = AddButton(manualCommandForm, "取消当前单位任务", () => SubmitUnitTask("取消任务"));
            manualCommandResult = AddText(manualCommandForm, "", "fivepoint-command-result");
            pointDraftSummary = AddText(manualCommandForm, "", "fivepoint-draft");
            serverClient.CommandFinished += OnPointPlanFinished;
            encounters = new Foldout { name = "fivepointEncounters", text = "最近交战记录", value = false };
            fivepointContent.Add(encounters);
            var encounterScroll = new ScrollView();
            encounterScroll.style.maxHeight = 140;
            encounters.Add(encounterScroll);
            encounterLog = AddText(encounterScroll, "", "body-text");
            encounterLog.name = "pointEncounterLog";
        }

        /// <summary>用兵种和编号区分同类单位，提交时仍使用原始编号。</summary>
        /// <param name="identity">本方单位编号。</param>
        /// <returns>下拉框中显示的兵种与单位编号。</returns>
        private string CommandUnitLabel(string identity)
        {
            if (string.IsNullOrEmpty(identity)) return "请选择本方单位";
            var unit = serverClient?.AuthorityView?.units?.FirstOrDefault(item => item.unit_id == identity);
            string type = unit?.unit_type switch
            {
                "ground" => "坦克兵", "recon" => "无人机", "support" => "补给兵", _ => "单位"
            };
            return type + " · " + identity;
        }

        /// <summary>打开时定位已播放的阶段，再按需读取该阶段的任务。</summary>
        private void ToggleStageTasks()
        {
            stageTasksOpen = !stageTasksOpen;
            stageTaskFailed = false;
            if (stageTasksOpen) stageTaskSelect.SetValueWithoutNotify(null);
            RefreshFivepointPanel();
        }

        /// <summary>阶段选项显示编号与对应的仿真时间区间。</summary>
        /// <param name="stage">从零起算的阶段序号。</param>
        /// <returns>阶段下拉列表中的文字。</returns>
        private static string StageTaskLabel(int stage) => $"第 {stage + 1} 阶段 · {stage * 60}–{(stage + 1) * 60} 秒";

        /// <summary>显示阶段末的任务状态和同阶段等待生效的指令。</summary>
        /// <param name="available">当前席位能否查看阶段任务。</param>
        /// <param name="current">最新已确认的对局状态。</param>
        /// <param name="played">当前播放画面对应的状态。</param>
        private void RefreshStageTasks(bool available, SandboxFivepointView current, SandboxFivepointView played)
        {
            stageTaskButton.style.display = available ? DisplayStyle.Flex : DisplayStyle.None;
            stageTaskPanel.style.display = available && stageTasksOpen ? DisplayStyle.Flex : DisplayStyle.None;
            if (!available || !stageTasksOpen) return;
            stageTaskButton.text = "收起阶段任务";
            int first = Math.Min(current.playback_origin_step / 12, 59);
            int latest = Math.Min(current.second / 60, 59);
            var pending = current.pending_assignments ?? Array.Empty<SandboxUnitAssignment>();
            int last = Math.Clamp(pending.Select(item => item.effective_second / 60).DefaultIfEmpty(latest).Max(), latest, 59);
            var choices = Enumerable.Range(first, last - first + 1).Select(StageTaskLabel).ToList();
            if (!stageTaskSelect.choices.SequenceEqual(choices)) stageTaskSelect.choices = choices;
            if (!choices.Contains(stageTaskSelect.value))
                stageTaskSelect.SetValueWithoutNotify(StageTaskLabel(Math.Clamp(played.second / 60, first, latest)));
            int stage = first + choices.IndexOf(stageTaskSelect.value);
            int endStep = (stage + 1) * 12;
            bool historical = endStep <= current.step;
            var source = historical ? (stageTaskFrame?.step == endStep ? stageTaskFrame : played.step == endStep ? played
                : current.step == endStep ? current : null) : stage == latest ? current : null;
            if (historical && source == null)
            {
                stageTaskSummary.text = stageTaskFailed ? "阶段任务读取失败，收起后可重新查看。" : "正在读取阶段任务…";
                if (!stageTaskLoading && !stageTaskFailed)
                {
                    stageTaskLoading = true;
                    if (!serverClient.LoadFivepointTaskFrame(endStep, loaded =>
                    {
                        stageTaskLoading = false;
                        stageTaskFrame = loaded;
                        stageTaskFailed = loaded == null && stageTaskSelect.value == StageTaskLabel(stage);
                    })) stageTaskLoading = false;
                }
                return;
            }
            var rows = (source?.unit_assignments ?? Array.Empty<SandboxUnitAssignment>())
                .Select(item => $"{CommandUnitLabel(item.unit_id)} · {item.task_text} · {item.status_text}（{item.effective_second} 秒生效）")
                .Concat(pending.Where(item => item.effective_second / 60 == stage)
                    .Select(item => $"{CommandUnitLabel(item.unit_id)} · {item.task_text} · 待生效（{item.effective_second} 秒）"))
                .ToArray();
            stageTaskSummary.text = rows.Length == 0 ? "该阶段暂无任务。" : string.Join("\n", rows);
        }

        /// <summary>按当前阵营刷新可选单位，并清除已失效的选择。</summary>
        private void RefreshCommandUnits()
        {
            var view = serverClient.AuthorityView;
            manualCommandUnit.style.display = ManualCommandSide ? DisplayStyle.Flex : DisplayStyle.None;
            var choices = (view?.units ?? Array.Empty<SandboxServerUnit>())
                .Where(unit => ManualCommandSide && unit.side == view.role && unit.position != null
                    && !unit.in_barracks && unit.durability > 0)
                .OrderBy(unit => unit.unit_type).ThenBy(unit => unit.unit_id)
                .Select(unit => unit.unit_id).ToList();
            string selected = manualCommandUnit.value;
            if (!manualCommandUnit.choices.SequenceEqual(choices)) manualCommandUnit.choices = choices;
            manualCommandUnit.SetValueWithoutNotify(choices.Contains(selected) ? selected : null);
            manualCommandUnit.SetEnabled(choices.Count > 0 && !pointGameSending);
        }

        /// <summary>在持续任务席位按兵种显示动作，并只提供本方可选接收单位。</summary>
        private void RefreshManualTaskChoices()
        {
            var view = serverClient?.AuthorityView;
            bool enabled = ManualCommandSide && view?.fivepoint?.persistent_tasks == true;
            manualTaskAction.style.display = enabled ? DisplayStyle.Flex : DisplayStyle.None;
            var identity = manualCommandUnit.value;
            var unit = view?.units?.FirstOrDefault(item => item.unit_id == identity);
            if (enabled && taskEditorUnit != identity)
            {
                taskEditorUnit = identity;
                var actions = new List<string> { "前往据点" };
                if (unit?.unit_type == "recon") actions.Add("原地侦察");
                if (unit?.unit_type == "support") actions.Add("补充能源");
                manualTaskAction.choices = actions;
                manualTaskAction.SetValueWithoutNotify(actions[0]);
                manualTargetPoint.SetValueWithoutNotify(null);
                manualSupportTarget.SetValueWithoutNotify(null);
                manualCommandText.SetValueWithoutNotify("");
            }
            bool supply = enabled && manualTaskAction.value == "补充能源";
            manualSupportTarget.style.display = supply ? DisplayStyle.Flex : DisplayStyle.None;
            manualTargetPoint.style.display = enabled && !supply && manualTaskAction.value != "原地侦察" ? DisplayStyle.Flex : DisplayStyle.None;
            manualTaskAction.SetEnabled(unit != null && !pointGameSending);
            if (!supply) return;
            var targets = manualCommandUnit.choices.Where(target => target != identity).ToList();
            if (!manualSupportTarget.choices.SequenceEqual(targets)) manualSupportTarget.choices = targets;
            if (!string.IsNullOrEmpty(manualSupportTarget.value) && !targets.Contains(manualSupportTarget.value))
            {
                manualSupportTarget.SetValueWithoutNotify(null);
                manualCommandText.SetValueWithoutNotify("");
            }
        }

        /// <summary>将当前选择写入可编辑指令框，单条和清单共用同一条指令。</summary>
        private void WriteManualTaskText()
        {
            manualCommandText.value = SelectedManualInstruction();
        }

        /// <summary>根据任务动作读取相应的目标，未选必需目标时返回空指令。</summary>
        private string SelectedManualInstruction()
        {
            string point = manualTargetPoint.value;
            string target = manualSupportTarget.value;
            return manualTaskAction.value switch
            {
                "原地侦察" => "原地侦察",
                "补充能源" => string.IsNullOrEmpty(target) ? "" : "补充能源 " + target,
                _ => string.IsNullOrEmpty(point) ? "" : "去 " + point
            };
        }

        /// <summary>按任务类型交给已有执行器，使用本方席位并在命令框内显示回执。</summary>
        private void SubmitManualCommand()
        {
            if (!ManualCommandSide || testRunning || deliveryRunning || pointGameSending || !serverClient.Healthy) return;
            string task = manualCommandText.value.Trim();
            if (task.Contains("配送") && task.Contains("饮用水"))
                StartCoroutine(RunDeliveryTest(task, manualCommandResult));
            else if (task.Contains("点名") || task.Contains("报到"))
                StartCoroutine(RunRollCall(task, manualCommandResult));
            else if (serverClient.AuthorityView.fivepoint.persistent_tasks)
            {
                if (task.Length > 0) SubmitUnitTask(task);
                else manualCommandResult.text = "请选择任务并填写所需目标。";
            }
            else if (task.IndexOf("P", StringComparison.OrdinalIgnoreCase) >= 0 || task.Contains("点"))
            {
                string identity = manualCommandUnit.value;
                if (string.IsNullOrEmpty(identity) || !manualCommandUnit.choices.Contains(identity))
                { manualCommandResult.text = "请先选择执行兵种，或在地图上点选本方单位。"; return; }
                if (!PointPlanOpen)
                {
                    manualCommandResult.text = PointPlanUnavailable(serverClient.AuthorityView.fivepoint);
                    return;
                }
                pointDraft[identity] = task;
                manualCommandResult.text = "";
                RefreshFivepointPanel();
            }
            else
                manualCommandResult.text = "请输入单位点名、饮用水配送或前往指定据点的指令。";
        }

        /// <summary>对单个单位提交指令，使用命令收据查询处理重发和超时。</summary>
        private void SubmitUnitTask(string text)
        {
            if (!ManualCommandSide || pointGameSending || serverClient.Busy || serverClient.HasPending || !serverClient.Healthy) return;
            string identity = manualCommandUnit.value;
            if (string.IsNullOrEmpty(identity) || !manualCommandUnit.choices.Contains(identity))
            { manualCommandResult.text = "请先选择本方单位。"; return; }
            pointGameSending = true;
            manualCommandResult.text = "正在提交任务";
            serverClient.Command("submit_fivepoint_plan", new SandboxPointPlan {
                expected_step = serverClient.AuthorityView.fivepoint.step,
                point_commands = new[] { new SandboxPointCommand { unit_id = identity, text = text } }
            });
        }

        private bool PointPlanOpen => ManualCommandSide && serverClient.AuthorityView.fivepoint.phase == "planning"
            && !serverClient.AuthorityView.fivepoint.planning_active
            && (serverClient.AuthorityView.fivepoint.waiting_sides ?? Array.Empty<string>()).Contains(serverClient.View.role);

        /// <summary>说明本方暂时无法录入据点指令的原因。</summary>
        /// <param name="current">服务端确认的当前轮状态。</param>
        /// <returns>与当前轮状态对应的录入提示。</returns>
        private static string PointPlanUnavailable(SandboxFivepointView current)
        {
            if (current.planning_active) return "正在生成共同规划，请稍后录入。";
            if (current.phase == "planning" || current.phase == "paused")
                return "本方本轮方案已提交，请在下一轮规划时录入。";
            return "请在下一轮规划开始后录入据点指令。";
        }

        /// <summary>根据权威状态说明当前轮在等待谁或正在执行哪一步。</summary>
        /// <param name="current">服务端确认的当前轮状态。</param>
        /// <param name="roundActive">本轮是否已排队或正在计算。</param>
        /// <returns>展示在回合操作上方的提示。</returns>
        private static string ManualRoundStatus(SandboxFivepointView current, bool roundActive)
        {
            if (current.persistent_tasks)
            {
                if (current.round_job_status == "failed") return current.round_job_error ?? "本段计算失败";
                if (current.phase == "paused") return "已暂停 · 可以提交单位任务";
                if (current.phase == "finished") return "对局已结束";
                int end = Math.Min((current.second / 60 + 1) * 60, 3600);
                return roundActive ? $"正在计算 {current.second}～{end} 秒" : $"已结算至 {current.second} 秒";
            }
            if (roundActive) return "正在计算本轮";
            if (current.phase == "technical_pause") return "共同规划暂停，等待主持人重试";
            if (current.planning_active) return "正在生成双方方案";
            if (current.phase == "planning")
            {
                string waiting = string.Join("、", (current.waiting_sides ?? Array.Empty<string>())
                    .Select(side => side == "red" ? "红方" : "蓝方"));
                return waiting.Length > 0 ? "等待" + waiting + "提交方案" : "等待同步本轮方案";
            }
            if (current.round_job_status == "failed") return "本轮计算失败，等待主持人重试";
            if (current.phase == "paused") return "双方方案已就绪，等待主持人推进";
            return "本轮进行中";
        }

        /// <summary>在玩家确认整份草稿后，通过原有回合事务提交。</summary>
        private void SubmitPointPlan()
        {
            bool unitMode = ManualCommandSide && serverClient.AuthorityView.fivepoint.persistent_tasks;
            if ((!unitMode && !PointPlanOpen) || pointDraft.Count == 0 || pointGameSending || serverClient.Busy || serverClient.HasPending || !serverClient.Healthy) return;
            pointGameSending = true;
            submittingUnitDraft = unitMode;
            manualCommandResult.text = unitMode ? "正在提交任务清单…" : "正在提交本方方案";
            serverClient.Command("submit_fivepoint_plan", new SandboxPointPlan {
                expected_step = serverClient.AuthorityView.fivepoint.step, point_commands = pointDraft.OrderBy(item => item.Key)
                    .Select(item => new SandboxPointCommand { unit_id = item.Key, text = item.Value }).ToArray()
            });
        }

        /// <summary>把选定单位的据点指令加入清单，同一单位再次加入时更新原行。</summary>
        private void AddUnitDraft()
        {
            if (!ManualCommandSide || !serverClient.AuthorityView.fivepoint.persistent_tasks || pointGameSending) return;
            string identity = manualCommandUnit.value;
            string instruction = (manualCommandText.value ?? "").Trim();
            if (instruction.Length == 0) instruction = SelectedManualInstruction();
            if (string.IsNullOrEmpty(identity) || !manualCommandUnit.choices.Contains(identity))
            { manualCommandResult.text = "请选择本方单位。"; return; }
            if (instruction.Length == 0)
            { manualCommandResult.text = "请选择任务并填写所需目标。"; return; }
            pointDraft[identity] = instruction;
            manualCommandResult.text = "";
            manualTargetPoint.SetValueWithoutNotify(null);
            manualSupportTarget.SetValueWithoutNotify(null);
            manualTaskAction.SetValueWithoutNotify("前往据点");
            manualCommandText.SetValueWithoutNotify("");
            RebuildUnitDraftList();
            RefreshFivepointPanel();
        }

        /// <summary>仅在草稿变更时重建可修改和移除的清单行。</summary>
        private void RebuildUnitDraftList()
        {
            unitDraftList.Clear();
            foreach (var entry in pointDraft.OrderBy(item => item.Key))
            {
                var row = new VisualElement();
                row.AddToClassList("fivepoint-task-row");
                unitDraftList.Add(row);
                AddText(row, CommandUnitLabel(entry.Key) + " · " + entry.Value, "fivepoint-task-description");
                AddButton(row, "修改", () =>
                {
                    manualCommandUnit.value = entry.Key;
                    string action = entry.Value.StartsWith("补充能源 ") ? "补充能源" :
                        entry.Value == "原地侦察" || entry.Value == "侦察" ? "原地侦察" : "前往据点";
                    manualTaskAction.SetValueWithoutNotify(action);
                    RefreshManualTaskChoices();
                    manualSupportTarget.SetValueWithoutNotify(action == "补充能源" ? entry.Value.Substring("补充能源 ".Length) : null);
                    manualTargetPoint.SetValueWithoutNotify(null);
                    manualCommandText.value = entry.Value;
                });
                AddButton(row, "移除", () =>
                {
                    pointDraft.Remove(entry.Key);
                    RebuildUnitDraftList();
                    RefreshFivepointPanel();
                });
            }
        }

        /// <summary>仅在服务器明确接受后清除本轮草稿。</summary>
        /// <param name="kind">已核对收据的命令类型。</param>
        /// <param name="succeeded">服务端是否接受方案。</param>
        private void OnPointPlanFinished(string kind, bool succeeded)
        {
            if (!pointGameSending || kind != "submit_fivepoint_plan") return;
            pointGameSending = false;
            if (serverClient.AuthorityView?.fivepoint?.persistent_tasks == true)
            {
                var receipt = serverClient.LastTaskReceipt;
                if (submittingUnitDraft)
                {
                    submittingUnitDraft = false;
                    if (succeeded && receipt != null)
                    {
                        int count = receipt.received_count > 0 ? receipt.received_count : 1;
                        manualCommandResult.text = $"已接收 {count} 条指令，统一于 {receipt.effective_second / 60:D2}:{receipt.effective_second % 60:D2} 生效。";
                        pointDraft.Clear();
                        RebuildUnitDraftList();
                    }
                    else manualCommandResult.text = serverClient.LastCommandError + " 清单已保留。";
                    return;
                }
                if (!succeeded || receipt == null)
                    manualCommandResult.text = serverClient.LastCommandError;
                else if (!string.IsNullOrEmpty(receipt.superseded_by))
                    manualCommandResult.text = $"{receipt.unit_id} 的「{receipt.task_text}」已被同一时刻的新指令替换。";
                else
                    manualCommandResult.text = $"已接收 {receipt.unit_id} · {receipt.task_text} · {receipt.effective_second / 60:D2}:{receipt.effective_second % 60:D2} 生效";
                return;
            }
            if (succeeded) pointDraft.Clear();
            manualCommandResult.text = succeeded ? "本方方案已提交。" : serverClient.LastCommandError;
        }

        /// <summary>按当前播放帧登记最近可见的交战，切换席位、分支或回退时清空。</summary>
        /// <param name="view">地图与血条正在显示的同一服务端帧。</param>
        private void RefreshEncounterLog(SandboxServerView view)
        {
            var events = encounterCursor.Read(view);
            if (encounterCursor.Reset)
            {
                recentEncounters.Clear();
                events = (view?.attack_events ?? Array.Empty<SandboxAttackEvent>())
                    .Where(item => item?.source != null && item.target != null && item.at == view.fivepoint?.second)
                    .GroupBy(item => item.event_id).Select(group => group.First()).ToArray();
            }
            recentEncounters.AddRange(events);
            if (recentEncounters.Count > 12) recentEncounters.RemoveRange(0, recentEncounters.Count - 12);
            encounterLog.text = recentEncounters.Count == 0 ? "当前席位尚未收到交战记录。" : string.Join("\n",
                recentEncounters.AsEnumerable().Reverse().Select(item => $"{item.at:0} 秒　{item.source.unit_id} → {item.target.unit_id}　耐久 −{item.amount:0.##}，剩余 {item.hp_after:0.##}"));
        }

        /// <summary>在阵营席位展示测试入口、协同记录及独立的点名入口。</summary>
        private void BuildRollCallForm()
        {
            testToggle = AddButton(fivepointContent, "测试", () => {
                testOpen = !testOpen;
                if (!testOpen) movementStageNotice.style.display = DisplayStyle.None;
                RefreshFivepointPanel();
                if (testOpen && serverClient.View?.fivepoint != null) testInstruction.Focus();
            });
            testForm = new VisualElement();
            fivepointContent.Add(testForm);
            testInstruction = new TextField("普通物资配送指令") { multiline = true, maxLength = 300 };
            testInstruction.AddToClassList("field");
#if UNITY_WEBGL && !UNITY_EDITOR
            testInstruction.isReadOnly = true;
            testInstruction.RegisterCallback<ClickEvent>(click => EditTestDraft(testInstruction));
            testInstruction.RegisterCallback<NavigationSubmitEvent>(submit => EditTestDraft(testInstruction));
#endif
            testForm.Add(testInstruction);
            var testButtons = new VisualElement();
            testButtons.style.flexDirection = FlexDirection.Row;
            testButtons.style.flexWrap = Wrap.Wrap;
            testForm.Add(testButtons);
            movementStageNotice = AddText(testForm, "当前是正式对局。兵种移动测试可在开局准备阶段执行。", "body-text");
            movementStageNotice.style.display = DisplayStyle.None;
            foreach (string title in new[] { DeliveryTestTitle, RelayTestTitle })
            {
                var button = new Button { text = title };
                button.style.width = Length.Percent(46);
                button.style.flexGrow = 1;
                button.clicked += () => {
                    movementStageNotice.style.display = DisplayStyle.None;
                    selectedTestButton?.RemoveFromClassList("primary-button");
                    selectedTestButton = button;
                    button.AddToClassList("primary-button");
                    RefreshFivepointPanel();
                };
                testButtons.Add(button);
            }
            movementNoticeButton = AddButton(testButtons, "兵种移动测试", () => {
                movementStageNotice.style.display = movementStageNotice.style.display.value == DisplayStyle.None
                    ? DisplayStyle.Flex : DisplayStyle.None;
            });
            movementNoticeButton.style.width = Length.Percent(100);
            preparationTestNotice = AddText(testForm, "开局准备中。场上补给和协同记录会随本局正式回放更新。", "body-text");
            preparationTestNotice.style.display = DisplayStyle.None;
            receiptTest = new Foldout { text = "交战回执测试", value = false };
            testForm.Add(receiptTest);
            receiptUnit = new DropdownField("地图单位");
            receiptTest.Add(receiptUnit);
            receiptPartner = new DropdownField("可见对方单位");
            receiptTest.Add(receiptPartner);
            receiptSubmit = AddButton(receiptTest, "发送测试回执", SubmitDisplayReceipt);
            receiptStatus = AddText(receiptTest, "", "body-text");
            relayForm = new VisualElement();
            relayForm.style.display = DisplayStyle.None;
            testForm.Add(relayForm);
            relayPoint = new DropdownField("三兵种接力据点");
            relayForm.Add(relayPoint);
            relayStatus = AddText(relayForm, "", "body-text");
            relayPoint.RegisterValueChangedCallback(change => RefreshPointRelay(serverClient.View?.fivepoint));
            deliveryForm = new VisualElement();
            deliveryForm.style.display = DisplayStyle.None;
            testForm.Add(deliveryForm);
            BuildPreparationSupply();
            fieldReceiptFoldout = new Foldout { text = "场上能源补给与维修回执", value = true };
            deliveryForm.Add(fieldReceiptFoldout);
            var receiptScroll = new ScrollView(ScrollViewMode.Vertical);
            receiptScroll.style.maxHeight = 140;
            fieldReceiptFoldout.Add(receiptScroll);
            fieldReceiptText = AddText(receiptScroll, "", "body-text");
            fieldReceiptFoldout.RegisterValueChangedCallback(change => {
                if (change.newValue) RefreshFieldReceipts(serverClient.View?.fivepoint);
            });
            warehouseTestControls = new VisualElement();
            deliveryForm.Add(warehouseTestControls);
            AddText(warehouseTestControls, "独立配送测试 · 每次重新备货 12 箱。例：从 A 仓向 B 仓配送 3 箱饮用水。", "body-text");
            deliverySubmit = AddButton(warehouseTestControls, "提交给支援智能体", () => StartCoroutine(RunDeliveryTest()), "primary-button");
            deliveryResult = new Label();
            deliveryResult.style.whiteSpace = WhiteSpace.Normal;
            warehouseTestControls.Add(deliveryResult);
            rollCallFoldout = new Foldout { text = "单位点名", value = false };
            testForm.Add(rollCallFoldout);
            testTask = new TextField("本方点名任务") { multiline = true, maxLength = 300 };
            testTask.AddToClassList("field");
            rollCallFoldout.Add(testTask);
            testStatus = new Label();
            testStatus.style.whiteSpace = WhiteSpace.Normal;
            testSubmit = AddButton(rollCallFoldout, "提交点名测试", () => StartCoroutine(RunRollCall()), "primary-button");
            rollCallFoldout.Add(testStatus);
            movementPreviewHint = AddText(testForm, "双方履带副本移动测试位于主持人席位。", "body-text");
            detailsToggle = new Foldout { text = "对局详情", value = false };
            testForm.Add(detailsToggle);
            detailsToggle.RegisterValueChangedCallback(change => fivepointDetails.style.display =
                change.newValue ? DisplayStyle.Flex : DisplayStyle.None);
        }

        /// <summary>在补给测试内选择当前青岚地图的供方和接收单位。</summary>
        private void BuildPreparationSupply()
        {
            preparationSupplyForm = new VisualElement();
            deliveryForm.Add(preparationSupplyForm);
            preparationSupplySource = new DropdownField("保障车");
            preparationSupplyForm.Add(preparationSupplySource);
            preparationSupplyTarget = new DropdownField("接收单位");
            preparationSupplyForm.Add(preparationSupplyTarget);
            AddText(preparationSupplyForm, "交接部署试走能源。接收单位满额时，可先用兵种移动测试消耗一部分。", "body-text");
            preparationSupplySubmit = AddButton(preparationSupplyForm, "执行测试补给", SubmitPreparationSupply, "primary-button");
            preparationSupplyStatus = AddText(preparationSupplyForm, "", "body-text");
            preparationSupplyReceipt = AddText(preparationSupplyForm, "", "body-text");
            preparationSupplyReplay = AddButton(preparationSupplyForm, "播放补给反馈", PlayPreparationSupplyFeedback);
            serverClient.CommandFinished += OnPreparationSupplyCommandFinished;
        }

        /// <summary>将手动选择的测试能源交接写入当前准备局。</summary>
        private void SubmitPreparationSupply()
        {
            var view = serverClient.AuthorityView;
            if (!IsPreparationSide(view) || !IsPreparationSide(serverClient.View) || !serverClient.Healthy
                || serverClient.Busy || serverClient.HasPending || waitingPreparationSupply) return;
            var sourceId = preparationSupplySource.value;
            var targetId = preparationSupplyTarget.value;
            if (string.IsNullOrEmpty(sourceId) || string.IsNullOrEmpty(targetId) || sourceId == targetId)
            { preparationSupplyStatus.text = "请选择保障车和另一个本方接收单位。"; return; }
            waitingPreparationSupply = true;
            preparationSupplyStatus.text = "正在提交测试能源交接…";
            SendServerCommand("movement_order", new SandboxDeploymentSupplyOrder { unit_id = sourceId, target_unit_id = targetId }, view.context);
        }

        /// <summary>在当前席位接收提交结果，交付数值始终以服务器回执为准。</summary>
        /// <param name="commandType">已核对的服务器命令类型。</param>
        /// <param name="succeeded">服务器是否提交成功。</param>
        private void OnPreparationSupplyCommandFinished(string commandType, bool succeeded)
        {
            if (!waitingPreparationSupply || commandType != "movement_order") return;
            waitingPreparationSupply = false;
            preparationSupplyStatus.text = succeeded ? "" : (serverClient.LastCommandError ?? "测试补给未提交。");
            if (succeeded && serverClient.Healthy) PlayPreparationSupplyFeedback();
        }

        /// <summary>从当前准备局的真实交付回执播放地图反馈。</summary>
        private void PlayPreparationSupplyFeedback()
        {
            var view = serverClient.View;
            var receipt = view?.deployment_supply_test;
            if (!IsPreparationSide(view) || !HasPreparationSupplyReceipt(receipt)) return;
            ShowPreparationDelivery(receipt);
        }

        /// <summary>判断准备视图是否带有一笔有效交付，忽略空回执的默认字段。</summary>
        /// <param name="receipt">当前准备局的本方交付回执。</param>
        /// <returns>有供方、接收方及正交付量时为真。</returns>
        private static bool HasPreparationSupplyReceipt(SandboxDeploymentSupplyReceipt receipt) =>
            !string.IsNullOrEmpty(receipt?.source_id) && !string.IsNullOrEmpty(receipt.target_id) && receipt.amount > 0;

        /// <summary>按当前本方部署视图刷新可选单位与最近一笔测试回执。</summary>
        /// <param name="view">同一席位的当前准备视图。</param>
        private void RefreshPreparationSupply(SandboxServerView view)
        {
            var units = (view.units ?? Array.Empty<SandboxServerUnit>())
                .Where(unit => unit.side == view.role && unit.durability > 0 && unit.position != null && !unit.in_barracks)
                .OrderBy(unit => unit.unit_id).ToArray();
            var sources = units.Where(unit => unit.unit_type == "support").Select(unit => unit.unit_id).ToList();
            var targets = units.Select(unit => unit.unit_id).ToList();
            if (!preparationSupplySource.choices.SequenceEqual(sources)) preparationSupplySource.choices = sources;
            if (!preparationSupplyTarget.choices.SequenceEqual(targets)) preparationSupplyTarget.choices = targets;
            if (!sources.Contains(preparationSupplySource.value)) preparationSupplySource.SetValueWithoutNotify(sources.FirstOrDefault());
            if (!targets.Contains(preparationSupplyTarget.value)) preparationSupplyTarget.SetValueWithoutNotify(
                targets.FirstOrDefault(id => id != preparationSupplySource.value));
            preparationSupplySubmit.SetEnabled(sources.Count > 0 && targets.Count > 1 && serverClient.Healthy
                && !serverClient.Busy && !serverClient.HasPending && !waitingPreparationSupply);
            var receipt = view.deployment_supply_test;
            bool hasReceipt = HasPreparationSupplyReceipt(receipt);
            preparationSupplyReplay.style.display = hasReceipt ? DisplayStyle.Flex : DisplayStyle.None;
            preparationSupplyReceipt.text = !hasReceipt
                ? "本方尚无测试能源交付记录。" :
                $"最近交付 · {receipt.source_id} → {receipt.target_id} · {receipt.amount:0.######}\n"
                + $"保障车 {receipt.source_before:0.######} → {receipt.source_after:0.######}\n"
                + $"接收单位 {receipt.target_before:0.######} → {receipt.target_after:0.######}";
        }

        /// <summary>核对服务器回执后，在原地图定位并标记所选单位。</summary>
        private void SubmitDisplayReceipt()
        {
            string unitId = receiptUnit.value;
            string partnerId = receiptPartner.value;
            if (!IsPreparationSide(serverClient.View) || string.IsNullOrEmpty(unitId)) return;
            int generation = testGeneration;
            string branch = testBranch;
            receiptStatus.text = "正在请求测试回执…";
            serverClient.PreviewDisplayReceipt(unitId, receipt => {
                if (!SameTestSeat(generation, branch) || !IsPreparationSide(serverClient.View)) return;
                if (receipt?.kind != "preparation_display_test" || receipt.branch_id != branch
                    || receipt.unit_id != unitId || !Guid.TryParse(receipt.receipt_id, out Guid receiptId))
                { receiptStatus.text = "未收到有效测试回执，请重新发送。"; return; }
                receiptStatus.text = $"测试回执 {receiptId.ToString("N").Substring(0, 8)} · {unitId} 已确认";
                if (world.FindUnit(unitId) == null) { receiptStatus.text += " · 单位已离场"; return; }
                receiptPulseUnit = unitId;
                receiptPulseStarted = Time.unscaledTime;
                var partner = string.IsNullOrEmpty(partnerId) ? null : world.FindUnit(partnerId)?.GetComponent<SandboxUnitView>();
                if (!string.IsNullOrEmpty(partnerId) && partner == null)
                { receiptStatus.text += "\n对方单位已离开视野，请重新选择。"; return; }
                bool playing = world.PreviewReceiptAnimation(unitId, partner);
                if (playing && partner != null)
                {
                    Bounds frame = world.FindUnit(unitId).GetComponent<SandboxUnitView>().VisualBounds;
                    frame.Encapsulate(partner.VisualBounds);
                    frame.Expand(4f);
                    cameraRig.FrameMovementPreview(frame);
                    receiptStatus.text += $"\n动画预览：{unitId} → {partnerId} · 弹迹与受击反馈";
                }
                else
                {
                    cameraRig.Locate(unitId, UnitLocateViewport());
                    receiptStatus.text += playing ? "\n当前没有可见对方单位，仅预览炮口。" : "\n本单位显示地图高亮；选择坦克可预览炮口动画。";
                }
                RebuildMapLabels();
            });
        }

        /// <summary>在开局准备阶段提供单单位移动测试。</summary>
        private void BuildPreparationMovement()
        {
            preparationMovement = new Foldout { text = "兵种移动测试", value = false };
            fivepointContent.Add(preparationMovement);
            preparationUnit = new DropdownField("本方单位");
            preparationUnit.AddToClassList("field");
            preparationMovement.Add(preparationUnit);
            preparationDestination = new TextField("目的地") { maxLength = 80 };
            preparationDestination.AddToClassList("field");
#if UNITY_WEBGL && !UNITY_EDITOR
            preparationDestination.isReadOnly = true;
            preparationDestination.RegisterCallback<ClickEvent>(click => EditTestDraft(preparationDestination));
            preparationDestination.RegisterCallback<NavigationSubmitEvent>(submit => EditTestDraft(preparationDestination));
#endif
            preparationMovement.Add(preparationDestination);
            AddText(preparationMovement, "输入地图上的完整地点名称或编号，例如“中央城市”。", "body-text");
            preparationMoveSubmit = AddButton(preparationMovement, "开始移动", SubmitPreparationMovement, "primary-button");
            preparationMoveStatus = AddText(preparationMovement, "", "body-text");
            preparationMoveRetry = AddButton(preparationMovement, "用原请求重试", serverClient.RetryPending);
            preparationMoveRetry.style.display = DisplayStyle.None;
            serverClient.CommandFinished += OnPreparationMovementCommandFinished;
        }

        /// <summary>判断当前席位是否处于青岚五点的准备部署阶段。</summary>
        /// <param name="view">用于检查阶段与权限的服务器视图。</param>
        /// <returns>红方或蓝方在开局准备阶段时为真。</returns>
        private static bool IsPreparationSide(SandboxServerView view) =>
            view?.ruleset?.rule_version == "qinglan-fivepoint-custom-v1.1" && view.fivepoint == null
            && view.clock?.phase == "preparing" && (view.role == "red" || view.role == "blue");

        /// <summary>解析用户点名的公开地图地点并提交既有部署移动。</summary>
        private void SubmitPreparationMovement()
        {
            var view = serverClient.AuthorityView;
            if (!IsPreparationSide(view) || !IsPreparationSide(serverClient.View) || !view.spatial_test
                || view.capabilities?.can_test_movement != true || !serverClient.Healthy || serverClient.Busy || serverClient.HasPending)
            { preparationMoveStatus.text = "等待准备阶段的服务端状态同步后再提交。"; return; }
            string unitId = preparationUnit.value;
            if (!(view.units ?? Array.Empty<SandboxServerUnit>()).Any(unit => unit.unit_id == unitId
                && unit.side == view.role && unit.durability > 0))
            { preparationMoveStatus.text = "请选择可移动的本方单位。"; return; }
            string destination = (preparationDestination.value ?? "").Trim();
            if (destination.Length == 0)
            { preparationMoveStatus.text = "请输入地图地点名称或编号。"; return; }
            var points = world.MapPoints;
            var point = points.FirstOrDefault(candidate => string.Equals(candidate.id, destination, StringComparison.OrdinalIgnoreCase));
            if (point == null)
            {
                var matches = points.Where(candidate => candidate.name == destination).Take(2).ToArray();
                if (matches.Length != 1)
                {
                    preparationMoveStatus.text = matches.Length == 0 ? "未找到该地点，请核对地图名称或编号。" : "存在同名地点，请输入地点编号。";
                    return;
                }
                point = matches[0];
            }
            if (!world.TryBusinessPosition(new Vector3(point.x, 0, point.z), out Vector2 position))
            { preparationMoveStatus.text = "目标不在地图可操作范围内。"; return; }

            submittedPreparationUnit = unitId;
            submittedPreparationPlace = string.IsNullOrEmpty(point.name) ? point.id : $"{point.id}（{point.name}）";
            submittedPreparationRoute = null;
            waitingPreparationMove = true;
            preparationMoveStatus.text = $"{unitId} → {submittedPreparationPlace} · 正在规划路线…";
            selectedId = unitId;
            world.Select(unitId);
            SubmitMovement(unitId, "move", ServerPosition(position.x, position.y));
        }

        /// <summary>接收部署移动的提交结果，使用已同步的路线标识绑定后续状态。</summary>
        /// <param name="commandType">服务端处理的指令类型。</param>
        /// <param name="succeeded">服务端是否确认指令成功。</param>
        private void OnPreparationMovementCommandFinished(string commandType, bool succeeded)
        {
            if (!waitingPreparationMove || commandType != "movement_order") return;
            waitingPreparationMove = false;
            if (!succeeded)
            {
                preparationMoveStatus.text = $"{submittedPreparationUnit} → {submittedPreparationPlace} · {serverClient.LastCommandError}";
                submittedPreparationUnit = null;
                return;
            }
            preparationMoveStatus.text = $"{submittedPreparationUnit} → {submittedPreparationPlace} · 已提交，等待服务器位置更新。";
            if (world.IsUnitAnimating(submittedPreparationUnit) && !cameraRig.IsFollowing)
                cameraRig.Follow(submittedPreparationUnit);
            RefreshPreparationMovement(serverClient.View);
        }

        /// <summary>根据当前准备视图更新可选单位、移动状态与坐标。</summary>
        /// <param name="view">当前阵营已经同步的地图视图。</param>
        private void RefreshPreparationMovement(SandboxServerView view)
        {
            bool visible = IsPreparationSide(view) && IsPreparationSide(serverClient.AuthorityView);
            preparationMovement.style.display = visible ? DisplayStyle.Flex : DisplayStyle.None;
            if (!visible) return;
            var units = view.units ?? Array.Empty<SandboxServerUnit>();
            var choices = units.Where(unit => unit.side == view.role && unit.durability > 0)
                .Select(unit => unit.unit_id).OrderBy(id => id).ToList();
            if (!preparationUnit.choices.SequenceEqual(choices)) preparationUnit.choices = choices;
            preparationUnit.SetEnabled(choices.Count != 0);
            preparationMoveSubmit.SetEnabled(view.capabilities?.can_test_movement == true && serverClient.Healthy
                && !serverClient.Busy && !serverClient.HasPending && choices.Count != 0);
            bool checkingReceipt = waitingPreparationMove && serverClient.IsCheckingCommandReceipt;
            preparationMoveRetry.style.display = checkingReceipt ? DisplayStyle.Flex : DisplayStyle.None;
            preparationMoveRetry.SetEnabled(!serverClient.Busy);
            if (waitingPreparationMove)
            {
                if (checkingReceipt)
                    preparationMoveStatus.text = $"{submittedPreparationUnit} → {submittedPreparationPlace} · 等待服务器回执，正在核对原请求。";
                return;
            }
            if (submittedPreparationUnit == null) return;
            var route = view.movement_paths?.FirstOrDefault(path => path.deployment_test && path.unit_id == submittedPreparationUnit);
            var unitState = units.FirstOrDefault(unit => unit.unit_id == submittedPreparationUnit);
            if (route == null || unitState?.position == null || (submittedPreparationRoute != null && submittedPreparationRoute != route.route_id)) return;
            submittedPreparationRoute = route.route_id;
            preparationMovementPlaying = world.IsUnitAnimating(submittedPreparationUnit);
            string progress = preparationMovementPlaying ? "地图行进动画播放中" : route.status == "arrived" ? "已到达" : unitState.status;
            preparationMoveStatus.text = $"{submittedPreparationUnit} → {submittedPreparationPlace} · {progress}\n"
                + $"服务器位置（{unitState.position.x}，{unitState.position.y}）";
        }

        /// <summary>按当前播放帧展示所选据点的接力进度和实际参与单位。</summary>
        /// <param name="frame">当前席位正在播放的五点对局帧。</param>
        private void RefreshPointRelay(SandboxFivepointView frame)
        {
            relayPoint.style.display = frame != null ? DisplayStyle.Flex : DisplayStyle.None;
            if (frame == null) { relayStatus.text = "本局启用五点规则后，可在此查看据点接力记录。"; return; }
            var points = (frame.points ?? Array.Empty<SandboxFivepointPoint>()).Select(point => point.point_id).ToList();
            if (!relayPoint.choices.SequenceEqual(points)) relayPoint.choices = points;
            if (!points.Contains(relayPoint.value)) relayPoint.SetValueWithoutNotify(points.FirstOrDefault());
            if (frame.point_relays == null || points.Count == 0)
            {
                relayStatus.text = "当前播放帧没有据点接力记录。";
                return;
            }
            var relay = frame.point_relays.FirstOrDefault(item => item.point_id == relayPoint.value);
            bool complete = !string.IsNullOrEmpty(relay?.support_id);
            string ground = !string.IsNullOrEmpty(relay?.ground_id)
                ? $"{relay.ground_id} · {relay.ground_second} 秒" : "等待履带单位到点";
            string delivery = complete
                ? $"{relay.support_id} → {relay.ground_id} · {(relay.category == "hp" ? "维修" : "能源")} +{relay.amount} · {relay.support_second} 秒"
                : "等待保障车向点内接应单位补能或维修";
            relayStatus.text = $"播放 {frame.second} 秒 · {(complete ? "接力完成" : "接力待完成")}\n"
                + "无人机飞越：" + (relay == null ? "等待飞越据点" : $"{relay.recon_id} · {relay.recon_second} 秒")
                + $"\n履带接应：{ground}\n保障交付：{delivery}";
        }

        /// <summary>显示当前播放步内本方已结算的能源和维修交付，回看其他步时同步切换。</summary>
        /// <param name="frame">服务器按席位投影的当前播放帧。</param>
        private void RefreshFieldReceipts(SandboxFivepointView frame)
        {
            if (!fieldReceiptFoldout.value) return;
            if (frame == null) { fieldReceiptText.text = "本局启用五点规则后，可在此查看实际补给与维修回执。"; return; }
            string heading = $"第 {frame.step} 步 · {frame.second} 秒\n";
            if (frame.field_deliveries == null)
            {
                fieldReceiptText.text = heading + "此帧未提供交付记录。";
                return;
            }
            string entries = string.Join("\n", frame.field_deliveries
                .Where(receipt => receipt != null && (receipt.category == "energy" || receipt.category == "hp"))
                .Select(receipt => $"{receipt.source_id} {receipt.Caption(false)} → {receipt.target_id} {receipt.Caption(true)}"));
            fieldReceiptText.text = heading + (entries.Length == 0 ? "本步无本方能源补给或维修交付。" : entries);
        }

        /// <summary>提交一笔独立配送任务，显示后端结算的仓库变化和实交数量。</summary>
        /// <param name="command">命令框传入的指令，省略时读取原配送输入框。</param>
        /// <param name="output">当前入口的回执区域。</param>
        /// <returns>等待本方支援智能体选择配送车的协程。</returns>
        private IEnumerator RunDeliveryTest(string command = null, Label output = null)
        {
            if (deliveryRunning || (command == null && selectedTestButton?.text != DeliveryTestTitle) || serverClient.View?.fivepoint == null) yield break;
            string task = command ?? testInstruction.value.Trim();
            output ??= deliveryResult;
            if (task.Length == 0) { output.text = "请先输入配送任务。"; yield break; }
            int generation = testGeneration;
            string branch = testBranch;
            deliveryRunning = true;
            manualCommandSubmit.SetEnabled(false);
            deliverySubmit.SetEnabled(false);
            output.text = "已提交，正在等待支援智能体派车…";
            yield return serverClient.RunWarehouseDelivery(task, (result, error) => {
                if (!SameTestSeat(generation, branch)) return;
                deliveryRunning = false;
                manualCommandSubmit.SetEnabled(ManualCommandSide && serverClient.Healthy && !testRunning);
                deliverySubmit.SetEnabled(true);
                output.text = error != null ? "配送失败：" + error :
                    $"{task}\n{result.status} · {result.vehicle} · 饮用水申请 {result.requested} 箱，实交 {result.delivered} 箱" +
                    $"\nA 仓 {result.source_before} → {result.source_after} 箱，B 仓 {result.destination_before} → {result.destination_after} 箱" +
                    (string.IsNullOrEmpty(result.reason) ? "" : "\n" + result.reason);
            });
        }

        /// <summary>依次将模型选中的单位标在当前地图上，切换席位或分支即停止显示。</summary>
        /// <param name="command">命令框传入的指令，省略时读取原点名输入框。</param>
        /// <param name="output">当前入口的报到进度区域。</param>
        /// <returns>等待点名结果并依次显示单位的协程。</returns>
        private IEnumerator RunRollCall(string command = null, Label output = null)
        {
            string task = command ?? testTask.value.Trim();
            output ??= testStatus;
            if (testRunning) yield break;
            if (task.Length == 0) { output.text = "请输入本方点名任务"; yield break; }
            testRunning = true;
            manualCommandSubmit.SetEnabled(false);
            testSubmit.SetEnabled(false);
            testTask.SetEnabled(false);
            output.text = "任务已提交，正在等待本方模型下达点名指令…";
            int generation = testGeneration;
            string branch = testBranch;
            SandboxServerClient.RollCallOrder order = null;
            string error = null;
            yield return serverClient.RollCall(task, (result, detail) => { order = result; error = detail; });
            if (!SameTestSeat(generation, branch)) yield break;
            if (error != null) output.text = error;
            else
            {
                int displayed = 0;
                foreach (string identity in order.unit_ids)
                {
                    if (!SameTestSeat(generation, branch)) yield break;
                    if (!mapLabels.ContainsKey(identity) || world.FindUnit(identity) == null) continue;
                    testUnitId = identity;
                    RebuildMapLabels();
                    output.text = $"模型已下达点名指令 · {identity} 报到（{++displayed}/{order.unit_ids.Length}）";
                    yield return new WaitForSecondsRealtime(1.5f);
                }
                if (!SameTestSeat(generation, branch)) yield break;
                testUnitId = null;
                RebuildMapLabels();
                output.text = $"点名结束 · 模型指定 {order.unit_ids.Length} 个单位，地图已标记 {displayed} 个";
            }
            testRunning = false;
            manualCommandSubmit.SetEnabled(ManualCommandSide && serverClient.Healthy && !deliveryRunning);
            testSubmit.SetEnabled(true);
            testTask.SetEnabled(true);
        }

        private bool SameTestSeat(int generation, string branch) => serverClient.ConnectionGeneration == generation
            && serverClient.AuthorityView?.context?.branch_id == branch && testBranch == branch;

        /// <summary>展示统一播放帧中的本方任务事实，主持人不读取双方私有任务。</summary>
        private void BuildFivepointTasks()
        {
            SetText("drawerTitle", "五点任务执行状态");
            SandboxFivepointView frame = serverClient.View.fivepoint;
            AddText(drawerContent, "播放时刻 " + frame.second + " 秒；状态由完整规则步结算。", "body-text");
            if (serverClient.View.role == "host") { AddText(drawerContent, "私有任务仅在本方席位展示。", "body-text"); return; }
            foreach (SandboxFivepointTask task in frame.own_tasks ?? Array.Empty<SandboxFivepointTask>())
                AddText(drawerContent, task.task_id + " · " + task.unit_id + "\n" + task.status
                    + " · 已执行 " + task.active_steps + " 步" + (string.IsNullOrEmpty(task.reason) ? "" : "\n" + task.reason), "body-text");
        }

        /// <summary>展示当前共同边界的本方候选全文；采用绑定打开时的权威依据。</summary>
        private void BuildFivepointPlan()
        {
            SetText("drawerTitle", "五点候选任务与人工确认");
            SandboxServerView authority = serverClient.AuthorityView;
            SandboxFivepointView current = authority.fivepoint;
            AddText(drawerContent, "当前规划边界 " + current.second + " 秒 · 与历史画面播放时刻分别显示", "body-text");
            if (authority.role == "host") { AddText(drawerContent, "主持人只启动共同规划，不查看双方私有候选。", "body-text"); return; }
            if (current.control_mode == "auto")
            {
                SetText("drawerTitle", "本方最近一次调度");
                AddText(drawerContent, string.IsNullOrEmpty(current.dispatch_summary)
                    ? "等待双方完成共同规划后显示本方记录。" : current.dispatch_summary, "body-text");
                if (!string.IsNullOrEmpty(current.dispatch_json))
                {
                    var details = new Foldout { text = "观察、兵种上报、指挥输出与裁判记录 JSON", value = false };
                    details.Add(new TextField { multiline = true, isReadOnly = true, value = current.dispatch_json });
                    drawerContent.Add(details);
                }
                return;
            }
            if (current.control_mode != "manual") return;
            AddText(drawerContent, "候选包含单位动作、任务依赖、持续时间和预授权补给分支。采用前可逐项检查全文。", "body-text");
            var content = new TextField("本方候选全文") { multiline = true, isReadOnly = true,
                value = string.IsNullOrEmpty(current.planning_candidate_json) ? "当前边界没有待确认的本方候选。" : current.planning_candidate_json };
            content.AddToClassList("field");
            drawerContent.Add(content);
            SandboxServerContext basis = authority.context;
            bool reviewable = serverClient.Healthy && !serverClient.HasPending
                && current.phase == "planning" && !current.planning_active
                && (current.waiting_sides ?? Array.Empty<string>()).Contains(authority.role);
            AddButton(drawerContent, "采用以上本方候选", () => SendServerCommand("submit_fivepoint_plan",
                new SandboxFivepointDecision { expected_step = current.step, use_candidate = true }, basis), "primary-button")
                .SetEnabled(reviewable && !string.IsNullOrEmpty(current.planning_candidate_json));
            AddButton(drawerContent, "驳回并保留旧任务", () => SendServerCommand("submit_fivepoint_plan",
                new SandboxFivepointDecision { expected_step = current.step, decision = "reject" }, basis)).SetEnabled(reviewable);
        }

        /// <summary>使用实际五点分项显示当前或归档结果，不套用历史三点加权公式。</summary>
        /// <param name="frame">同一播放时刻或所选档案中的五点投影。</param>
        private void BuildFivepointResultReport(SandboxFivepointView frame)
        {
            ReportHeading("青岚五点结果", "占点、击毁与资源", "总分上限120分；全灭优先，正常到时比较总分，再比较控制点步。");
            var toolbar = SettingsGroup(settingsContent, "report-toolbar");
            AddButton(toolbar, "当前对局", () => { resultArchiveTitle = null; showingPreview = false; RenderSettingsSection(); }, "report-button");
            AddButton(toolbar, "历史档案", () => NavigateReport("history"), "report-button");
            var card = ReportCard(settingsContent, string.IsNullOrEmpty(resultArchiveTitle) ? "当前播放结果" : resultArchiveTitle);
            SandboxFivepointResult result = frame.result;
            bool ended = result != null && !string.IsNullOrEmpty(result.reason);
            string verdict = !ended ? "对局进行中" : result.reason == "technical_abort" ? "技术中止 · 不产生竞技胜者"
                : result.winner == "red" ? "红方胜" : result.winner == "blue" ? "蓝方胜" : "平局";
            AddText(card, verdict, "report-verdict");
            AddText(card, "仿真时刻 " + frame.second + " 秒 · " + (ended ? result.reason : "当前预估，不是终局成绩"), "report-description");
            if (ended && result.scores != null)
            {
                AddFivepointScore(card, "红方", result.scores.red);
                AddFivepointScore(card, "蓝方", result.scores.blue);
            }
            else if (frame.own_score != null) AddFivepointScore(card, "本方预估", frame.own_score);
            AddText(card, "占点分 = 70 × 控制点步 / 3600\n击毁分 = 20 × 有效击毁价值 / 敌方初始总价值\n资源分 = 15 × 能源比例 + 9 × 弹药比例 + 6 × 材料比例\n提前结束保持初始分母，显示舍入不参与判胜。", "report-calculation");
        }

        /// <summary>按服务端精确账本显示四项得分。</summary>
        /// <param name="parent">承载结果的容器。</param>
        /// <param name="caption">阵营或本方预估说明。</param>
        /// <param name="score">服务端已经计算的分项。</param>
        private void AddFivepointScore(VisualElement parent, string caption, SandboxFivepointScore score)
        {
            if (score == null) return;
            AddText(parent, caption + " · 总分 " + SandboxFivepointView.Display(score.total)
                + "\n占点 " + SandboxFivepointView.Display(score.control) + " · 击毁 " + SandboxFivepointView.Display(score.destruction)
                + " · 资源 " + SandboxFivepointView.Display(score.resource), "report-calculation");
        }

        /// <summary>创建自动对局卡片，默认展示自然语言，原始调度记录按需展开。</summary>
        private void BuildAgentCard()
        {
            agentCard = new ScrollView { name = "agentMatchCard" };
            fivepointPanel.Add(agentCard);
            var header = SettingsGroup(agentCard, "agent-card-header");
            AddText(header, "五点占领", "agent-card-title");
            agentSeat = AddText(header, "", "agent-card-seat");
            agentTime = AddText(agentCard, "", "agent-card-caption");
            agentScore = AddText(agentCard, "", "agent-card-score");
            agentPoints = AddText(agentCard, "", "agent-card-body");
            var dispatch = SettingsGroup(agentCard, "agent-card-dispatch");
            AddText(dispatch, "指挥调度", "agent-card-heading");
            agentStatus = AddText(dispatch, "", "agent-card-body");
            agentDispatch = AddText(dispatch, "", "agent-card-body");
            agentRecord = new Foldout { text = "查看原始 JSON", value = false };
            dispatch.Add(agentRecord);
            agentJson = new TextField { multiline = true, isReadOnly = true };
            agentRecord.Add(agentJson);
            agentRecord.RegisterValueChangedCallback(change => {
                var view = serverClient.View;
                agentJson.SetValueWithoutNotify(change.newValue && (view?.role == "red" || view?.role == "blue")
                    ? view.fivepoint?.dispatch_json ?? "" : "");
            });
            agentRun = AddButton(agentCard, "停止连续运行", () => serverClient.ToggleFivepointAutomatic());
            agentRetry = AddButton(agentCard, "重试共同规划", () => {
                if (serverClient.AuthorityView?.fivepoint?.phase == "technical_pause")
                    serverClient.Command("retry_fivepoint_planning");
                else serverClient.ProduceFivepointRound();
            });
        }

        /// <summary>从当前席位的播放帧绘制卡片，主持人运行控件使用最新服务器状态。</summary>
        /// <param name="frame">当前正在观看的五点播放帧。</param>
        /// <param name="current">服务器最新五点状态。</param>
        private void RefreshAgentCard(SandboxFivepointView frame, SandboxFivepointView current)
        {
            string seat = serverClient.View.role;
            bool host = seat == "host" && serverClient.AuthorityView?.role == "host";
            bool ended = !string.IsNullOrEmpty(frame.result?.reason);
            agentSeat.text = seat == "red" ? "红方" : seat == "blue" ? "蓝方" : "主持人";
            agentTime.text = $"Agent 对抗  ·  已播放 {frame.second} / 3600 秒";
            var scores = ended ? frame.result.scores : null;
            agentScore.text = (scores == null ? "占点分" : "终局总分") + "    红 " +
                SandboxFivepointView.Display(scores == null ? frame.public_control?.red : scores.red?.total) +
                "   /   蓝 " + SandboxFivepointView.Display(scores == null ? frame.public_control?.blue : scores.blue?.total);
            agentPoints.text = string.Join("   ", (frame.points ?? Array.Empty<SandboxFivepointPoint>()).Select(point =>
                point.point_id + " " + (point.contested ? "争夺中" : point.owner == "red" ? "红" : point.owner == "blue" ? "蓝" : "中立")));
            agentStatus.text = ended ? (frame.result.reason == "technical_abort" ? "技术中止" :
                    frame.result.winner == "red" ? "红方获胜" : frame.result.winner == "blue" ? "蓝方获胜" : "平局")
                : current?.phase == "technical_pause" ? "共同规划暂停，等待重试。"
                : current?.round_job_status == "failed" ? "本轮计算失败，等待重试。"
                : frame.second == 0 && serverClient.FivepointWaitingForRound ? "等待首轮结果"
                : frame.planning_active ? "双方正在规划本轮任务。" : "当前回合按五点规则推进。";
            bool side = seat == "red" || seat == "blue";
            agentDispatch.text = side ? (string.IsNullOrEmpty(frame.dispatch_summary) ? "等待本方兵种上报和指挥签发。" : frame.dispatch_summary)
                : "切换到红方或蓝方席位，可查看该方的兵种上报和指挥签发记录。";
            string raw = side ? frame.dispatch_json : null;
            agentRecord.style.display = string.IsNullOrEmpty(raw) ? DisplayStyle.None : DisplayStyle.Flex;
            if (string.IsNullOrEmpty(raw)) agentRecord.SetValueWithoutNotify(false);
            string visibleJson = agentRecord.value ? raw ?? "" : "";
            if (agentJson.value != visibleJson) agentJson.SetValueWithoutNotify(visibleJson);
            bool retry = current?.phase == "technical_pause" || current?.round_job_status == "failed";
            bool active = host && current != null && current.phase != "finished";
            agentRetry.style.display = active && retry ? DisplayStyle.Flex : DisplayStyle.None;
            agentRetry.text = current?.phase == "technical_pause" ? "重试共同规划" : "重试本轮计算";
            agentRun.style.display = active && !retry ? DisplayStyle.Flex : DisplayStyle.None;
            agentRun.text = serverClient.FivepointAutomatic ? "停止连续运行" : "连续运行";
            bool ready = serverClient.Healthy && !serverClient.Busy && !serverClient.HasPending;
            agentRun.SetEnabled(ready);
            agentRetry.SetEnabled(ready);
        }

        /// <summary>展示同一播放帧中的五点、余额、任务和终局；技术按钮依据当前权威状态。</summary>
        private void RefreshFivepointPanel()
        {
            SandboxFivepointView frame = serverMode ? serverClient.View?.fivepoint : null;
#if UNITY_WEBGL && !UNITY_EDITOR
            if (frame?.control_mode != "auto" && !string.IsNullOrEmpty(browserAgentState))
                PublishBrowserAgentBoard(null, null);
#endif
            bool currentPreparation = serverMode && serverClient.AuthorityView?.ruleset?.rule_version == "qinglan-fivepoint-custom-v1.1"
                && serverClient.AuthorityView.clock.phase == "preparing";
            bool preparing = serverMode && frame == null && currentPreparation;
            if (fivepointPanel == null && (frame != null || preparing))
            {
                fivepointPanel = new VisualElement { name = "fivepointPanel" };
                fivepointContent = new ScrollView { name = "fivepointContent" };
                fivepointPanel.Add(fivepointContent);
                BuildAgentCard();
                fivepointSummary = new Label(); fivepointSummary.style.whiteSpace = WhiteSpace.Normal;
                fivepointDetails = new VisualElement();
                BuildManualCommandPanel();
                BuildRollCallForm();
                BuildPreparationMovement();
                movementPreviewButton = AddButton(fivepointContent, "双方履带副本 → P-05（仅移动测试）", ToggleMovementPreview);
                movementPreviewReport = new Label();
                movementPreviewReport.style.whiteSpace = WhiteSpace.Normal;
                fivepointContent.Add(movementPreviewReport);
                fivepointContent.Add(fivepointDetails);
                fivepointDetails.Add(fivepointSummary);
                fivepointPlanning = new Button(() => serverClient.PlanFivepoint()) { text = "启动双方共同规划" };
                fivepointAdvance = new Button(() => {
                    var current = serverClient.AuthorityView?.fivepoint;
                    if (current?.persistent_tasks == true && current.round_job_status != "failed")
                        serverClient.Command(current.phase == "running" ? "pause" : "continue", null);
                    else serverClient.ProduceFivepointRound();
                }) { name = "fivepointAdvance" };
                fivepointRetry = new Button(() => serverClient.Command("retry_fivepoint_planning")) { text = "重试共同规划" };
                fivepointDetails.Add(fivepointPlanning); fivepointDetails.Add(fivepointAdvance); fivepointDetails.Add(fivepointRetry);
                fivepointAdopt = new Button(() => ShowPanel("plan")) { text = "查看候选并确认采用" };
                fivepointReject = new Button(() => serverClient.Command("submit_fivepoint_plan", new SandboxFivepointDecision
                    { expected_step = serverClient.AuthorityView.fivepoint.step, decision = "reject" })) { text = "驳回并保留旧任务" };
                fivepointDetails.Add(fivepointAdopt); fivepointDetails.Add(fivepointReject);
                fivepointAutomatic = new Button(() => serverClient.ToggleFivepointAutomatic()) { text = "连续运行" };
                fivepointDetails.Add(fivepointAutomatic);
                fivepointEnableManual = new Button(() => serverClient.Command("enable_fivepoint",
                    new SandboxFivepointEnable { control_mode = "manual", persistent_tasks = true })) { text = "启用五点 · 持续任务" };
                fivepointEnableAuto = new Button(() => serverClient.Command("enable_fivepoint",
                    new SandboxFivepointEnable { control_mode = "auto" })) { text = "启用五点 · AI自动" };
                fivepointDetails.Add(fivepointEnableManual); fivepointDetails.Add(fivepointEnableAuto);
                root.Add(fivepointPanel);
            }
            if (fivepointPanel == null) return;
            bool preparationSide = preparing && IsPreparationSide(serverClient.View) && IsPreparationSide(serverClient.AuthorityView);
            var branch = serverClient.AuthorityView?.context?.branch_id;
            if (testGeneration != serverClient.ConnectionGeneration || testBranch != branch)
            {
                ClearMovementPreview();
                testGeneration = serverClient.ConnectionGeneration;
                testBranch = branch;
                fivepointContent.scrollOffset = Vector2.zero;
                agentRecord.SetValueWithoutNotify(false);
                agentCard.scrollOffset = Vector2.zero;
                manualCommandText.SetValueWithoutNotify("");
                manualCommandResult.text = "";
                manualCommandUnit.SetValueWithoutNotify(null);
                taskEditorUnit = null;
                manualTaskAction.SetValueWithoutNotify(null);
                manualSupportTarget.SetValueWithoutNotify(null);
                pointGameSending = false;
                pointDraft.Clear();
                submittingUnitDraft = false;
                unitDraftList.Clear();
                stageTasksOpen = stageTaskLoading = stageTaskFailed = false;
                stageTaskFrame = null;
                stageTaskSelect.SetValueWithoutNotify(null);
                manualTargetPoint.SetValueWithoutNotify(null);
                pointDraftStep = -1;
                testRunning = false;
                testOpen = preparationSide;
                movementStageNotice.style.display = DisplayStyle.None;
                testUnitId = null;
                detailsToggle.SetValueWithoutNotify(false);
                rollCallFoldout.SetValueWithoutNotify(false);
#if UNITY_WEBGL && !UNITY_EDITOR
                QiongtuCloseTestDraft();
                browserTestInput = null;
#endif
                preparationMovement.SetValueWithoutNotify(false);
                preparationUnit.SetValueWithoutNotify(null);
                preparationDestination.SetValueWithoutNotify("");
                preparationMoveStatus.text = "";
                submittedPreparationUnit = submittedPreparationPlace = submittedPreparationRoute = null;
                waitingPreparationMove = false;
                preparationMovementPlaying = false;
                waitingPreparationSupply = false;
                preparationSupplySource.SetValueWithoutNotify(null);
                preparationSupplyTarget.SetValueWithoutNotify(null);
                preparationSupplyStatus.text = "";
                preparationSupplyReceipt.text = "";
                receiptPulseUnit = null;
                receiptStatus.text = "";
                receiptUnit.SetValueWithoutNotify(null);
                receiptPartner.SetValueWithoutNotify(null);
                receiptTest.SetValueWithoutNotify(false);
                selectedTestButton?.RemoveFromClassList("primary-button");
                selectedTestButton = null;
                relayPoint.SetValueWithoutNotify(null);
                relayStatus.text = "";
                deliveryRunning = false;
                deliveryResult.text = "";
                fieldReceiptFoldout.SetValueWithoutNotify(true);
                fieldReceiptText.text = "";
                deliverySubmit.SetEnabled(true);
                testInstruction.SetValueWithoutNotify("");
                testTask.SetValueWithoutNotify("让本方所有单位依次报到");
                testStatus.text = "";
                testTask.SetEnabled(true);
                testSubmit.SetEnabled(true);
            }
            RefreshPreparationMovement(serverClient.View);
            bool sideTest = frame != null && (serverClient.View.role == "red" || serverClient.View.role == "blue");
            var current = serverClient.AuthorityView?.fivepoint;
            bool agentMatch = frame?.control_mode == "auto";
            fivepointPanel.EnableInClassList("fivepoint-agent", agentMatch);
            agentCard.style.display = agentMatch ? DisplayStyle.Flex : DisplayStyle.None;
            fivepointContent.style.display = agentMatch ? DisplayStyle.None : DisplayStyle.Flex;
            if (agentMatch)
            {
                fivepointPanel.RemoveFromClassList("fivepoint-narrow");
                fivepointPanel.RemoveFromClassList("fivepoint-manual");
                fivepointPanel.AddToClassList("ui-blocker");
                fivepointPanel.style.display = DisplayStyle.Flex;
                RefreshAgentCard(frame, current);
#if UNITY_WEBGL && !UNITY_EDITOR
                if (PublishBrowserAgentBoard(frame, current)) fivepointPanel.style.display = DisplayStyle.None;
#endif
                return;
            }
            bool manual = frame != null && current?.control_mode == "manual" && current.phase != "finished";
            bool showTests = !manual && (sideTest || preparationSide);
            bool movementTest = !manual && frame != null && serverClient.View.role == "host";
            bool hostSeat = serverClient.AuthorityView?.role == "host";
            bool roundActive = current?.round_job_status == "queued" || current?.round_job_status == "running";
            fivepointPanel.EnableInClassList("fivepoint-manual", manual);
            fivepointPanel.EnableInClassList("ui-blocker", manual);
            bool canViewStageTasks = frame != null && current?.persistent_tasks == true && !hostSeat;
            manualCommandPanel.style.display = manual || canViewStageTasks ? DisplayStyle.Flex : DisplayStyle.None;
            manualHostActions.style.display = manual && hostSeat ? DisplayStyle.Flex : DisplayStyle.None;
            manualCommandForm.style.display = ManualCommandSide ? DisplayStyle.Flex : DisplayStyle.None;
            if (manual)
            {
                if (fivepointAdvance.parent != manualHostActions) manualHostActions.Insert(0, fivepointAdvance);
                manualRoundTitle.text = hostSeat ? "手动对局 · 主持人" : "人工指令";
                pointGameStatus.text = current.persistent_tasks && current.phase == "finished" && frame.phase != "finished"
                    ? "正在播放已结算结果" : ManualRoundStatus(current, roundActive);
                pointGameScore.text = $"已播放 {frame.second} 秒 · 占点分 红 {SandboxFivepointView.Display(frame.public_control?.red)} / 蓝 {SandboxFivepointView.Display(frame.public_control?.blue)}";
                if (hostSeat && current.last_segment != null)
                    pointGameScore.text += $" · 上段 {current.last_segment.start_second}～{current.last_segment.end_second} 秒计算用时 {current.last_segment.compute_seconds:F2} 秒";
                if (hostSeat && current.persistent_tasks && serverClient.PlaybackTiming.FirstMovingTraceSeconds >= 0)
                {
                    var timing = serverClient.PlaybackTiming;
                    pointGameScore.text += $"\n本次观看 · 首次移动轨迹 {timing.FirstMovingTraceSeconds:F1} 秒 · 累计等待 {timing.WaitingSeconds:F1} 秒 · 最长等待 {timing.LongestWait:F1} 秒";
                }
                if (current.persistent_tasks && current.phase == "running" && frame.second >= current.second &&
                    serverClient.FivepointWaitingForRound)
                    pointGameScore.text += $" · 等待 {frame.second}～{Math.Min((frame.second / 60 + 1) * 60, 3600)} 秒的回放";
                if (ManualCommandSide) RefreshCommandUnits();
            }
            else if (fivepointAdvance.parent != fivepointDetails)
                fivepointDetails.Insert(2, fivepointAdvance);
            fivepointAdvance.EnableInClassList("primary-button", manual);
            if (canViewStageTasks && !manual)
            {
                manualRoundTitle.text = "人工指令";
                pointGameStatus.text = ManualRoundStatus(current, false);
                pointGameScore.text = $"已播放 {frame.second} 秒";
            }
            if (!stageTasksOpen) stageTaskButton.text = "阶段任务";
            RefreshStageTasks(canViewStageTasks, current, frame);
            bool commandReady = ManualCommandSide && serverClient.Healthy && !testRunning && !deliveryRunning && !pointGameSending;
            bool unitMode = current?.persistent_tasks == true;
            bool canSend = commandReady && !serverClient.Busy && !serverClient.HasPending;
            addUnitDraft.style.display = unitMode ? DisplayStyle.Flex : DisplayStyle.None;
            RefreshManualTaskChoices();
            unitDraftList.style.display = unitMode && pointDraft.Count > 0 ? DisplayStyle.Flex : DisplayStyle.None;
            if (unitMode && ManualCommandSide)
            {
                var points = (current.points ?? Array.Empty<SandboxFivepointPoint>()).Select(point => point.point_id).ToList();
                if (!manualTargetPoint.choices.SequenceEqual(points)) manualTargetPoint.choices = points;
            }
            manualCommandHint.text = unitMode ? manualTaskAction.value switch
                {
                    "原地侦察" => "无人机在当前位置完成一次侦察，停靠时先起飞。",
                    "补充能源" => "选本方接收单位，补至 100 能源。双方需停稳并在补给范围内，无人机需停靠。",
                    _ => "选单位和任务后加入清单，或仅执行当前指令。"
                }
                : "例如“去 P-05”或“去五号点占点”。同一单位以最后一次为准。";
            manualCommandSubmit.text = unitMode ? "仅执行当前指令" : "录入指令";
            manualTargetPoint.SetEnabled(commandReady);
            addUnitDraft.SetEnabled(commandReady);
            unitDraftList.SetEnabled(!pointGameSending);
            cancelPointTask.style.display = unitMode && ManualCommandSide ? DisplayStyle.Flex : DisplayStyle.None;
            cancelPointTask.SetEnabled(canSend);
            manualCommandText.SetEnabled(commandReady);
            manualCommandSubmit.SetEnabled(unitMode ? canSend : commandReady);
            if (!unitMode && pointDraftStep != (current?.step ?? -1))
            {
                pointDraft.Clear();
                pointDraftStep = current?.step ?? -1;
                manualCommandResult.text = "";
            }
            bool hasDraft = PointPlanOpen && pointDraft.Count > 0;
            pointDraftSummary.style.display = pointPlanSubmit.style.display = hasDraft ? DisplayStyle.Flex : DisplayStyle.None;
            if (unitMode) pointPlanSubmit.style.display = pointDraft.Count > 0 ? DisplayStyle.Flex : DisplayStyle.None;
            pointPlanSubmit.text = unitMode ? $"提交清单（{pointDraft.Count} 条）" : "提交本方本轮方案";
            if (hasDraft)
                pointDraftSummary.text = "本轮草稿\n" + string.Join("\n", pointDraft.OrderBy(item => item.Key)
                    .Select(item => item.Key + " · " + item.Value));
            pointPlanSubmit.SetEnabled(commandReady && !serverClient.Busy && !serverClient.HasPending);
            if (unitMode && ManualCommandSide)
            {
                string selected = manualCommandUnit.value;
                var accepted = current.pending_assignments?.FirstOrDefault(item => item.unit_id == selected);
                var applied = frame?.unit_assignments?.FirstOrDefault(item => item.unit_id == selected);
                pointDraftSummary.text = applied == null ? "" : $"当前任务 · {applied.task_text} · {applied.status_text}";
                var lastChange = frame?.task_events?.LastOrDefault(item => item.unit_id == selected &&
                    (item.kind == "task_cancelled" || item.kind == "task_replaced" || item.kind == "task_arrived"));
                if (lastChange != null)
                {
                    string change = lastChange.kind == "task_arrived" ? "到达目标" :
                        lastChange.kind == "task_cancelled" ? "原任务已取消" : "原任务已替换";
                    pointDraftSummary.text += $"\n最近变更 · {lastChange.second:0.##} 秒 · {change}";
                }
                if (accepted != null) pointDraftSummary.text += $"\n待生效 · {accepted.task_text} · {accepted.effective_second} 秒";
                pointDraftSummary.style.display = applied != null || accepted != null ? DisplayStyle.Flex : DisplayStyle.None;
            }
            encounters.style.display = frame?.control_mode == "manual" ? DisplayStyle.Flex : DisplayStyle.None;
            RefreshEncounterLog(frame?.control_mode == "manual" ? serverClient.View : null);
            movementPreviewButton.style.display = movementTest ? DisplayStyle.Flex : DisplayStyle.None;
            movementPreviewReport.style.display = movementTest && !string.IsNullOrEmpty(movementPreviewReport.text)
                ? DisplayStyle.Flex : DisplayStyle.None;
            testToggle.style.display = showTests ? DisplayStyle.Flex : DisplayStyle.None;
            testToggle.text = testOpen ? "收起测试" : "测试";
            testForm.style.display = showTests && testOpen ? DisplayStyle.Flex : DisplayStyle.None;
            preparationTestNotice.style.display = preparationSide ? DisplayStyle.Flex : DisplayStyle.None;
            receiptTest.style.display = preparationSide ? DisplayStyle.Flex : DisplayStyle.None;
            if (preparationSide && testOpen)
            {
                var available = (serverClient.View.units ?? Array.Empty<SandboxServerUnit>())
                    .Where(unit => unit.side == serverClient.View.role && unit.position != null && !unit.in_barracks && unit.durability > 0)
                    .Select(unit => unit.unit_id).OrderBy(id => id).ToList();
                if (!receiptUnit.choices.SequenceEqual(available)) receiptUnit.choices = available;
                if (!available.Contains(receiptUnit.value)) receiptUnit.SetValueWithoutNotify(available.FirstOrDefault());
                var partners = (serverClient.View.contacts ?? Array.Empty<SandboxServerUnit>())
                    .Where(unit => unit != null && unit.side != serverClient.View.role && unit.position != null)
                    .Select(unit => unit.unit_id).Distinct().OrderBy(id => id).ToList();
                if (!receiptPartner.choices.SequenceEqual(partners)) receiptPartner.choices = partners;
                if (!partners.Contains(receiptPartner.value)) receiptPartner.SetValueWithoutNotify(partners.FirstOrDefault());
                receiptPartner.SetEnabled(partners.Count > 0);
                receiptSubmit.SetEnabled(available.Count > 0 && serverClient.Healthy && !serverClient.Busy && !serverClient.HasPending);
                if (available.Count == 0) receiptStatus.text = "请先在本方部署一个地图单位。";
                else if (receiptStatus.text == "请先在本方部署一个地图单位。") receiptStatus.text = "";
            }
            testInstruction.style.display = sideTest && selectedTestButton?.text != RelayTestTitle
                ? DisplayStyle.Flex : DisplayStyle.None;
            bool showDelivery = selectedTestButton?.text == DeliveryTestTitle;
            bool showRelay = selectedTestButton?.text == RelayTestTitle;
            deliveryForm.style.display = showDelivery ? DisplayStyle.Flex : DisplayStyle.None;
            preparationSupplyForm.style.display = preparationSide ? DisplayStyle.Flex : DisplayStyle.None;
            fieldReceiptFoldout.style.display = sideTest ? DisplayStyle.Flex : DisplayStyle.None;
            relayForm.style.display = showRelay ? DisplayStyle.Flex : DisplayStyle.None;
            warehouseTestControls.style.display = sideTest ? DisplayStyle.Flex : DisplayStyle.None;
            movementNoticeButton.style.display = sideTest ? DisplayStyle.Flex : DisplayStyle.None;
            movementPreviewHint.style.display = sideTest ? DisplayStyle.Flex : DisplayStyle.None;
            rollCallFoldout.style.display = sideTest ? DisplayStyle.Flex : DisplayStyle.None;
            detailsToggle.style.display = sideTest && !manual ? DisplayStyle.Flex : DisplayStyle.None;
            if (!sideTest) movementStageNotice.style.display = DisplayStyle.None;
            if (testOpen && showDelivery && preparationSide) RefreshPreparationSupply(serverClient.View);
            if (testOpen && showDelivery && sideTest) RefreshFieldReceipts(frame);
            if (showTests && testOpen && showRelay) RefreshPointRelay(frame);
            fivepointSummary.style.display = manual ? DisplayStyle.None : DisplayStyle.Flex;
            fivepointDetails.style.display = previewVehicles.Count == 0 && (manual || !sideTest || (testOpen && detailsToggle.value))
                ? DisplayStyle.Flex : DisplayStyle.None;
            fivepointPanel.EnableInClassList("fivepoint-narrow", !manual && sideTest && !testOpen);
            fivepointPanel.style.display = frame == null && !preparing ? DisplayStyle.None : DisplayStyle.Flex;
            fivepointEnableManual.style.display = fivepointEnableAuto.style.display = preparing ? DisplayStyle.Flex : DisplayStyle.None;
            foreach (Button control in new[] { fivepointPlanning, fivepointAdvance, fivepointRetry, fivepointAdopt, fivepointReject, fivepointAutomatic })
                control.style.display = preparing ? DisplayStyle.None : DisplayStyle.Flex;
            if (preparing)
            {
                fivepointSummary.text = "五点规则\n双方准备完成后，由主持人冻结本局规则与操作模式。";
                bool ready = serverClient.Healthy && !serverClient.Busy && serverClient.AuthorityView.clock.ready.red && serverClient.AuthorityView.clock.ready.blue;
                fivepointEnableManual.SetEnabled(ready); fivepointEnableAuto.SetEnabled(ready);
            }
            if (frame == null) return;
            string summary = "";
            if (serverClient.FivepointWaitingForRound)
                summary += frame.step == 0 ? "等待首轮结果\n" : "等待后续轮次结果\n";
            if (!manual)
                summary = "五点对局 · 已播放 " + frame.second + " / 3600 秒\n" + summary
                    + "占点分 红 " + SandboxFivepointView.Display(frame.public_control?.red)
                    + " / 蓝 " + SandboxFivepointView.Display(frame.public_control?.blue) + "\n";
            summary += string.Join("\n", (frame.points ?? Array.Empty<SandboxFivepointPoint>()).Select(point => point.point_id
                + "：" + (point.owner == "red" ? "红方" : point.owner == "blue" ? "蓝方" : "中立")
                + (point.contested ? " · 争夺中" : "")
                + (string.IsNullOrEmpty(point.candidate) ? "" : " · 本方进度 " + Math.Max(point.progress, point.residence_seconds).ToString("0.##") + "/30秒")));
            if (frame.own_score != null)
                summary += "\n本方预估总分 " + SandboxFivepointView.Display(frame.own_score.total)
                    + " · 击毁 " + SandboxFivepointView.Display(frame.own_score.destruction)
                    + " · 资源 " + SandboxFivepointView.Display(frame.own_score.resource);
            if (frame.own_resources != null)
                summary += "\n能源 " + SandboxFivepointView.Display(frame.own_resources.energy)
                    + " · 弹药 " + SandboxFivepointView.Display(frame.own_resources.ammo)
                    + " · 材料 " + SandboxFivepointView.Display(frame.own_resources.material);
            summary += "\n" + string.Join("\n", (frame.own_tasks ?? Array.Empty<SandboxFivepointTask>())
                .GroupBy(task => task.status).Select(group => group.Key + "：" + group.Count()));
            if (frame.result != null && !string.IsNullOrEmpty(frame.result.reason))
                summary += "\n" + (frame.result.reason == "technical_abort" ? "技术中止，无竞技胜者"
                    : frame.result.winner == "red" ? "红方胜" : frame.result.winner == "blue" ? "蓝方胜" : "平局")
                    + " · " + frame.result.reason;
            if (frame.result?.scores != null && !string.IsNullOrEmpty(frame.result.reason))
                summary += "\n终局总分 红 " + SandboxFivepointView.Display(frame.result.scores.red?.total)
                    + " / 蓝 " + SandboxFivepointView.Display(frame.result.scores.blue?.total);
            fivepointSummary.text = summary;
            bool host = hostSeat && !serverClient.Busy && serverClient.Healthy;
            bool canPlan = current?.phase == "planning" && !current.planning_active;
            bool canRetryPlanning = current?.phase == "technical_pause";
            bool canContinue = current?.phase != "technical_pause" && current?.phase != "finished";
            bool canReview = PointPlanOpen && !serverClient.Busy && serverClient.Healthy;
            bool hasCandidate = canReview && !string.IsNullOrEmpty(current.planning_candidate_json);
            fivepointPlanning.SetEnabled(host && canPlan);
            fivepointAdvance.SetEnabled(host && !serverClient.HasPending && !roundActive
                && (current?.phase == "paused" || current?.phase == "running"));
            fivepointAdvance.text = roundActive ? "正在计算本轮" : manual ? "推进当前轮" : "按缓存推进当前轮";
            fivepointRetry.SetEnabled(host && canRetryPlanning);
            fivepointAdopt.SetEnabled(hasCandidate);
            fivepointReject.SetEnabled(canReview);
            fivepointAutomatic.SetEnabled(host && canContinue);
            fivepointAutomatic.text = serverClient.FivepointAutomatic ? "停止连续运行" : "连续运行";
            if (manual)
            {
                fivepointPlanning.style.display = hostSeat && canPlan ? DisplayStyle.Flex : DisplayStyle.None;
                fivepointRetry.style.display = hostSeat && canRetryPlanning ? DisplayStyle.Flex : DisplayStyle.None;
                fivepointAdopt.style.display = hasCandidate ? DisplayStyle.Flex : DisplayStyle.None;
                fivepointReject.style.display = canReview ? DisplayStyle.Flex : DisplayStyle.None;
                fivepointAutomatic.style.display = !unitMode && hostSeat && canContinue ? DisplayStyle.Flex : DisplayStyle.None;
                if (unitMode)
                {
                    fivepointAdvance.SetEnabled(host && !serverClient.HasPending && canContinue);
                    fivepointAdvance.text = current.round_job_status == "failed" ? "重试本段"
                        : current.phase == "running" ? "暂停对局" : current.second == 0 ? "开始对局" : "继续对局";
                }
            }
        }
    }
}
