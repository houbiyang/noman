using System;
using System.Linq;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox
{
    public sealed partial class SandboxHudController
    {
        private bool serverHistoryLoading, serverHistoryRefreshPending, archiveFormOpen, archiveSubmitting;
        private string serverHistoryOwner;
        private string serverArchiveMessage = "";
        private int serverHistoryQueryRevision;
        private SandboxServerArchiveList serverHistory;
        private SandboxServerSettleStage stageDraft;
        private string stageDraftKey;

        private string ServerHistoryOwner => serverClient?.View == null ? null : serverClient.View.game.game_id + "/" + serverClient.View.role;

        /// <summary>按服务端回执更新归档状态，并在连接空闲后刷新档案列表。</summary>
        /// <param name="succeeded">服务端是否确认归档成功。</param>
        private void OnServerArchiveFinished(bool succeeded)
        {
            serverArchiveMessage = succeeded ? "当前对局已归档" : "归档失败，请重试";
            archiveSubmitting = false;
            if (succeeded)
            {
                archiveFormOpen = false;
                historyName = "";
                historyPage = 0;
                serverHistoryRefreshPending = true;
            }
            if (settingsSection == "history" && settingsOverlay != null && serverMode) RenderSettingsSection();
        }

        private void RefreshServerHistory()
        {
            if (serverClient?.View == null) return;
            int revision = ++serverHistoryQueryRevision;
            // Polling shares the client transport. Queue the read instead of dropping the initial query.
            if (serverHistoryLoading || serverClient.Busy || serverClient.HasPending)
            {
                serverHistoryRefreshPending = true;
                historyMessage = "等待同步完成后读取档案；未清空已有记录";
                if (settingsSection == "history" && settingsOverlay != null && serverMode) RenderSettingsSection();
                return;
            }
            serverHistoryRefreshPending = false;
            string owner = ServerHistoryOwner;
            serverHistoryLoading = true;
            if (settingsSection == "history" && settingsOverlay != null && serverMode) RenderSettingsSection();
            serverClient.LoadArchives(list => {
                serverHistoryLoading = false;
                if (owner != ServerHistoryOwner || revision != serverHistoryQueryRevision)
                {
                    serverHistoryRefreshPending = true;
                    return;
                }
                if (list != null) serverHistory = list;
                historyMessage = list == null ? "服务端档案读取失败或同步忙碌，请重试；未清空已有记录" : "已从数据库读取当前席位档案";
                if (settingsSection == "history" && settingsOverlay != null && serverMode) RenderSettingsSection();
            }, historyPage * 20, historySearch, historyFilter == "全部记录" ? "all" : historyFilter == "已结束" ? "finished" : "active");
        }

        private void BuildServerHistoryReport()
        {
            ReportHeading("穹图 / 席位档案", "历史记录", "服务端历史 · 不可变席位观察档案。与浏览器预演和可恢复存档分开保存。");
            if (serverClient?.View == null) { AddText(settingsContent, "尚未取得后端视图，不能查询档案", "report-notice"); return; }
            if (serverHistoryOwner != ServerHistoryOwner)
            {
                serverHistoryOwner = ServerHistoryOwner; serverHistory = null; historyPage = 0;
                archiveFormOpen = false; archiveSubmitting = false; historyName = "";
                settingsContent.schedule.Execute(RefreshServerHistory);
            }
            var summary = SettingsGroup(settingsContent, "report-overview");
            SummaryCard(summary, "服务端档案", (serverHistory?.total ?? 0) + " 份", "当前对局 / 当前席位 · 结束自动归档");
            SummaryCard(summary, "访问席位", RoleLabel(role), "身份由后端 Bearer 会话核对");
            SummaryCard(summary, "存储方式", "数据库", "刷新或清理浏览器不会移除服务端档案");
            var controls = ReportCard(settingsContent, "归档与检索", "阶段确认、投降和结束归档都在同一事务内提交；不保存私有计划或写入上下文。");
            var actions = SettingsGroup(controls, "report-toolbar");
            var archiveButton = AddButton(actions, "归档当前对局", () => {
                archiveFormOpen = true;
                serverArchiveMessage = "";
                RenderSettingsSection();
                var content = settingsContent;
                content.Q<TextField>("serverHistoryName")?.Focus();
                content.schedule.Execute(() => {
                    var confirm = content.Q<Button>("confirmServerArchive");
                    if (confirm != null) content.ScrollTo(confirm);
                });
            }, "report-primary");
            archiveButton.name = "archiveServerMatch";
            archiveButton.SetEnabled(!archiveFormOpen && serverClient.Healthy);
            if (serverArchiveMessage.Length > 0) AddText(controls, serverArchiveMessage, "report-notice").name = "serverArchiveStatus";
            var refreshButton = AddButton(actions, serverHistoryLoading ? "正在读取…" : "刷新记录", RefreshServerHistory, "report-button");
            refreshButton.name = "refreshServerHistory";
            refreshButton.SetEnabled(!serverHistoryLoading);
            var newGame = AddButton(actions, "开始新对局", RequestNewGame, "report-button");
            newGame.name = "startNewGame";
            newGame.SetEnabled(serverClient.CanStartNewGame);
            if (serverClient.View.role != "host") AddText(controls, "切换到主持人席位可开始新对局。", "report-muted");
            if (archiveFormOpen) BuildServerArchiveForm(controls);
            var filters = SettingsGroup(controls, "report-toolbar");
            ReportSelect(filters, "记录状态", "serverHistoryStatus", new[] { "全部记录", "进行中", "已结束" }, historyFilter,
                value => { historyFilter = value; historyPage = 0; RefreshServerHistory(); });
            var search = new TextField("搜索名称（回车或离开输入框生效）") { value = historySearch, maxLength = 80, name = "serverHistorySearch", isDelayed = true };
            search.AddToClassList("settings-field"); search.AddToClassList("report-search"); filters.Add(search);
            search.RegisterValueChangedCallback(evt => { historySearch = evt.newValue; historyPage = 0; RefreshServerHistory(); });
            if (historyMessage.Length > 0) AddText(controls, historyMessage, "report-notice");
            var table = ReportCard(settingsContent);
            var horizontal = new ScrollView(ScrollViewMode.Horizontal); horizontal.AddToClassList("archive-horizontal"); table.Add(horizontal);
            var rows = SettingsGroup(horizontal, "archive-table");
            foreach (var archive in serverHistory?.items ?? Array.Empty<SandboxServerArchive>())
            {
                var row = SettingsGroup(rows, "archive-row");
                ArchiveCell(row, archive.title, "archive-title-cell");
                ArchiveCell(row, "服务端观察档案", "archive-type-cell");
                ArchiveCell(row, DateTimeOffset.Parse(archive.created_at).ToLocalTime().ToString("yyyy-MM-dd\nHH:mm:ss"), "archive-date-cell");
                ArchiveCell(row, "T+" + archive.simulation_step, "archive-step-cell"); ArchiveCell(row, archive.phase == "finished" ? "已结束" : "进行中", "archive-state-cell");
            }
            if (serverHistory?.items == null || serverHistory.items.Length == 0) AddText(rows, serverHistory == null ? "正在加载，或点击刷新记录。" : "没有匹配的服务端档案。", "archive-empty");
            var pages = SettingsGroup(table, "report-toolbar");
            AddText(pages, "共 " + (serverHistory?.total ?? 0) + " 条 · 第 " + (historyPage + 1) + " 页", "report-muted");
            if ((serverHistory?.total ?? 0) > 20)
            {
                AddButton(pages, "上一页", () => { historyPage--; RefreshServerHistory(); }, "report-button").name = "serverHistoryPrevious";
                pages.Q<Button>("serverHistoryPrevious").SetEnabled(historyPage > 0 && !serverHistoryLoading);
                AddButton(pages, "下一页", () => { historyPage++; RefreshServerHistory(); }, "report-button").name = "serverHistoryNext";
                pages.Q<Button>("serverHistoryNext").SetEnabled((historyPage + 1) * 20 < serverHistory.total && !serverHistoryLoading);
            }
        }

        /// <summary>显示归档名称，确认后以当前服务器快照提交。</summary>
        /// <param name="parent">归档与检索区。</param>
        private void BuildServerArchiveForm(VisualElement parent)
        {
            var form = ReportCard(parent, "归档对局信息");
            AddText(form, serverClient.View.game.title + " · " + RoleLabel(role), "report-muted");
            var name = new TextField("对局名称") { name = "serverHistoryName", maxLength = 80, value = historyName };
            name.AddToClassList("settings-field");
            name.RegisterValueChangedCallback(change => historyName = change.newValue);
            name.SetEnabled(!archiveSubmitting);
            form.Add(name);
            AddText(form, "留空时使用系统生成的名称。", "report-muted");
            var actions = SettingsGroup(form, "report-toolbar");
            var confirm = AddButton(actions, "确认归档", () => {
                serverArchiveMessage = "正在等待服务端确认归档";
                archiveSubmitting = true;
                if (!SaveCurrentHistory(false, out string message))
                {
                    archiveSubmitting = false;
                    serverArchiveMessage = message;
                }
                RenderSettingsSection();
            }, "report-primary");
            confirm.name = "confirmServerArchive";
            confirm.SetEnabled(!archiveSubmitting && serverClient.Healthy && !serverClient.Busy && !serverClient.HasPending);
            var cancel = AddButton(actions, "取消", () => {
                archiveFormOpen = false;
                historyName = "";
                serverArchiveMessage = "";
                RenderSettingsSection();
            }, "report-button");
            cancel.name = "cancelServerArchive";
            cancel.SetEnabled(!archiveSubmitting);
        }

        /// <summary>确认后由当前主持人创建并接入新的准备局。</summary>
        private void RequestNewGame()
        {
            ConfirmReportCommand("开始新对局？", "当前对局和已归档记录会保留。新对局从准备阶段开始，其他已打开的席位页面刷新后进入新对局。",
                () => serverClient.StartNewGame(EnterNewGame));
            SetText("confirmModalButton", "开始新对局");
        }

        /// <summary>进入新局前清理仍指向旧局的页面状态，并保留未保存的本机设置。</summary>
        private void EnterNewGame()
        {
            noticedEndKey = null;
            pendingEndResult = false;
            resultEvidence = null;
            resultArchiveTitle = null;
            resultManualArchive = null;
            resultManualArchivePoints = null;
            historyMessage = "";
            serverArchiveMessage = "";
            selectedHistory = null;
            CloseRecordedReplay();
            ClosePanel();
            if (settingsOverlay != null && !SettingsDirty) CloseSettings();
            Notify("已创建新对局，正在进入准备阶段");
        }

        private void BuildServerAdjudication()
        {
            var view = serverClient?.View;
            if (view?.victory == null || view.capabilities == null) return;
            if (view.capabilities.can_surrender)
            {
                var surrender = ReportCard(settingsContent, "提前结束", "本项目每队只有一个席位，开始 5 分钟后可由本方投降；主持人不能代投。");
                AddButton(surrender, "本方投降…", () => ConfirmReportCommand("确认本方投降？", "该操作将结束对局、本方失败，结果和档案提交到数据库。", () => SendServerCommand("surrender")), "report-button").name = "surrenderFromResult";
            }
            if (!view.capabilities.can_settle_goal_stage) return;
            int stage = view.clock.simulation_step / 15;
            string key = view.game.game_id + "/" + view.context.branch_id + "/" + stage;
            if (stageDraftKey != key)
            {
                stageDraftKey = key;
                stageDraft = new SandboxServerSettleStage { stage = stage, evidence = "", goals = Enumerable.Range(0, 6).Select(i => new SandboxServerGoalDecision { goal_id = (i < 3 ? "capture-" : "destroy-") + (i % 3 + 1), evidence = "" }).ToArray() };
            }
            var card = ReportCard(settingsContent, "阶段 " + stage + " / 主持人目标确认", "逐项确认三个占领目标和三个摧毁目标。不是单位击杀计数；双方完成情况独立登记。依据为公开裁定文本，不可填写私有计划或凭据。提交后不可覆盖。");
            var summary = new TextField("阶段裁定依据") { value = stageDraft.evidence, maxLength = 500 }; summary.AddToClassList("settings-field");
            summary.RegisterValueChangedCallback(evt => stageDraft.evidence = evt.newValue); card.Add(summary);
            foreach (var goal in stageDraft.goals)
            {
                var row = SettingsGroup(card, "report-toolbar"); AddText(row, goal.goal_id, "report-card-title");
                var red = new Toggle("红方完成") { value = goal.red_completed }; red.RegisterValueChangedCallback(evt => goal.red_completed = evt.newValue); row.Add(red);
                var blue = new Toggle("蓝方完成") { value = goal.blue_completed }; blue.RegisterValueChangedCallback(evt => goal.blue_completed = evt.newValue); row.Add(blue);
                var reason = new TextField("目标依据") { value = goal.evidence, maxLength = 300 }; reason.AddToClassList("settings-field");
                reason.RegisterValueChangedCallback(evt => goal.evidence = evt.newValue); card.Add(reason);
            }
            AddButton(card, "确认本阶段裁定…", () => {
                if (string.IsNullOrWhiteSpace(stageDraft.evidence) || stageDraft.goals.Any(g => string.IsNullOrWhiteSpace(g.evidence))) { resultMessage = "每个目标与阶段都必须填写裁定依据"; RenderSettingsSection(); return; }
                var input = stageDraft; var basis = view.context;
                ConfirmReportCommand("确认阶段裁定？", "将公开保存六个目标依据并由服务器计算分数，提交后不可覆盖。第三阶段裁定后自动结束并归档。", () => serverClient.Command("settle_goal_stage", input, basis));
            }, "report-primary");
            card.Q<Button>().name = "confirmStageResult";
            card.Q<Button>().SetEnabled(!serverClient.Busy && !serverClient.HasPending);
        }

        private void ConfirmReportCommand(string title, string message, Action submit)
        {
            SetText("modalTitle", title); SetText("modalMessage", message); SetText("confirmModalButton", "确认提交");
            modalAction = submit;
            var backdrop = root.Q("modalBackdrop"); backdrop.RemoveFromClassList("hidden"); backdrop.BringToFront();
            root.Q<Button>("cancelModalButton").Focus();
        }
    }
}
