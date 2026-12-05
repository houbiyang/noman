using System;
using System.Collections;
using System.Collections.Generic;
using System.Text;
using UnityEngine;
using UnityEngine.Networking;
#if UNITY_WEBGL && !UNITY_EDITOR
using System.Runtime.InteropServices;
#else
using System.Net.Http;
using System.Net.Http.Headers;
#endif

namespace Qiongtu.Sandbox
{
    /// <summary>区分本机后端连接状态与命令执行记录。</summary>
    public enum SandboxClientLogCategory { Connection, Command }

    /// <summary>仅保存可展示的本机连接与命令摘要。</summary>
    public sealed class SandboxClientLogEntry
    {
        public string Time { get; }
        public string Message { get; }
        public SandboxClientLogCategory Category { get; }
        public bool IsError { get; }

        /// <summary>创建不含席位凭据和请求正文的运行记录。</summary>
        /// <param name="message">供页面展示的操作摘要。</param>
        /// <param name="category">连接或命令分类。</param>
        /// <param name="isError">该记录是否表示失败。</param>
        public SandboxClientLogEntry(string message, SandboxClientLogCategory category, bool isError)
        {
            Time = DateTime.Now.ToString("HH:mm:ss");
            Message = message;
            Category = category;
            IsError = isError;
        }
    }

    /// <summary>只在成功读取并校验后发布权威视图，不把请求中的目标当作已提交事实。</summary>
    public sealed class SandboxServerClient : MonoBehaviour
    {
        private string endpoint, gameId, bearer, mapId, mapHash;
        private string responseBody, pendingBody, pendingKey, pendingCommandType, pendingBranchId;
        private long responseCode;
        private float nextPoll;
        private string automaticRole;
        private string queuedMovementKind;
        private object queuedMovementPayload;
        private readonly List<(int generation, string branch, string kind, string side, string unitType, object payload)> deploymentQueue = new();
        private SandboxServerBarracksSpawn submittingSpawn;
        private readonly List<SandboxClientLogEntry> recentLogs = new List<SandboxClientLogEntry>();
        private string lastConnectionIssue;
#if UNITY_WEBGL && !UNITY_EDITOR
        private bool webComplete;
        private int webSequence;
        [DllImport("__Internal")]
        private static extern void SandboxBackendFetch(string receiver, int sequence, string url, string method, string token, string body, string key);
        [DllImport("__Internal")]
        private static extern void QiongtuReadDispatchHistory(string url, string token);

        /// <summary>使用现有席位会话单独读取已签发历史，不占用对局命令连接。</summary>
        /// <param name="branch">当前显示的五点分支。</param>
        public void ReadAgentBoardHistory(string branch)
        {
            var authority = AuthorityView;
            if (!Healthy || authority?.fivepoint?.control_mode != "auto" || authority.context?.branch_id != branch ||
                (authority.role != "red" && authority.role != "blue")) return;
            QiongtuReadDispatchHistory(endpoint + "/games/" + gameId + "/fivepoint/dispatch-history?branch_id=" +
                Uri.EscapeDataString(branch), bearer);
        }
#endif
        public event Action Changed;
        public event Action<string> Feedback;
        public event Action<string, bool> CommandFinished;
        /// <summary>最近一次已确认的命令失败原因，供命令完成回调显示。</summary>
        public string LastCommandError { get; private set; }
        public SandboxUnitAssignment LastTaskReceipt { get; private set; }
        public event Action LogChanged;
        public IReadOnlyList<SandboxClientLogEntry> RecentLogs => recentLogs;
        public SandboxServerView View { get; private set; }
        public SandboxServerView AuthorityView { get; private set; }
        private readonly SandboxFivepointPlayback fivepointPlayback = new SandboxFivepointPlayback();
        private string previousPlaybackKey;
        private int previousPlayedStep;
        private int? fivepointSeekStep;
        public int FivepointSeekRevision { get; private set; }
        public bool FivepointSeekPending => fivepointSeekStep.HasValue;
        private readonly Dictionary<int, SandboxServerView> fivepointFrames = new Dictionary<int, SandboxServerView>();
        private SandboxServerView segmentTarget;
        /// <summary>当前动画段的运动依据，结算数据仍取已播放的视图。</summary>
        public SandboxServerView FivepointSegmentTarget => segmentTarget;
        public SandboxFivepointPlayback PlaybackTiming => fivepointPlayback;
        /// <summary>当前播放须等待本轮剩余结果。</summary>
        public bool FivepointWaitingForRound => View?.fivepoint != null && !IsFivepointFinished(View)
            && segmentTarget == null;
        public bool FivepointAutomatic { get; private set; }
        public int ConnectionGeneration { get; private set; }
        public bool Busy { get; private set; }
        public bool Healthy { get; private set; }
        public bool HasPending => pendingBody != null || queuedMovementKind != null;
        /// <summary>提交未返回可确认结果，客户端正在按原请求核对回执。</summary>
        public bool IsCheckingCommandReceipt => pendingBody != null && commandReceiptUncertain;
        private bool commandReceiptUncertain;
        /// <summary>主持人连接空闲时可以创建新对局。</summary>
        public bool CanStartNewGame => Healthy && !Busy && !HasPending && View?.role == "host";
        public string Status { get; private set; } = "尚未连接后端";

        /// <summary>保留最近一百条公开摘要，避免轮询和长时间运行占用无限内存。</summary>
        /// <param name="message">不包含凭据、请求正文或原始响应的摘要。</param>
        /// <param name="category">连接或命令分类。</param>
        /// <param name="isError">是否显示为失败记录。</param>
        private void AddLog(string message, SandboxClientLogCategory category, bool isError = false)
        {
            recentLogs.Add(new SandboxClientLogEntry(message, category, isError));
            if (recentLogs.Count > 100) recentLogs.RemoveAt(0);
            LogChanged?.Invoke();
        }

        /// <summary>配置本地显示地图身份，服务端版本不一致时禁止发布画面。</summary>
        public void Initialize(string expectedMapId, string expectedHash) { mapId = expectedMapId; mapHash = expectedHash; }

        /// <summary>通过本机同源接入服务获取所选角色会话，不要求用户填写连接参数。</summary>
        /// <param name="role">红方、蓝方或主持人的后端角色标识。</param>
        /// <returns>请求已开始时返回真；原命令未核对或网络忙碌时返回假。</returns>
        public bool ConnectAutomatically(string role)
        {
            if (Busy || HasPending || (role != "red" && role != "blue" && role != "host")) return false;
            ConnectionGeneration++;
            automaticRole = role; endpoint = null; bearer = null; gameId = null; View = null; Healthy = false;
            ResetFivepointPlayback(null);
            Status = "正在自动接入后端…";
            AddLog("开始接入本机后端 · " + role, SandboxClientLogCategory.Connection);
            StartCoroutine(AutomaticConnect());
            return true;
        }

        /// <summary>申请单席位后读取权威视图，失败时保留等待状态并延时重试。</summary>
        private IEnumerator AutomaticConnect()
        {
            Busy = true; Changed?.Invoke();
            yield return Request("POST", LocalLaunchOrigin() + "/api/local-session",
                JsonUtility.ToJson(new SandboxServerLaunchInput { role = automaticRole, map_hash = mapHash, capture_layout_sha256 = SandboxCaptureLayout.ContentHash }), null, null);
            SandboxServerLaunch launch = responseCode == 200 ? ReadJson<SandboxServerLaunch>() : null;
            Busy = false;
            if (launch == null || launch.role != automaticRole || !Connect(launch.api_url, launch.game_id, launch.access_token))
            {
                Healthy = false; Status = responseCode == 200 ? "接入信息无效，正在等待重试" : PublicError();
                if (lastConnectionIssue != Status) { lastConnectionIssue = Status; AddLog("接入失败 · " + Status, SandboxClientLogCategory.Connection, true); }
                nextPoll = Time.realtimeSinceStartup + 3;
                Changed?.Invoke();
            }
        }

        /// <summary>通过当前主持人席位创建新局；取得有效接入信息后才切换连接。</summary>
        /// <param name="created">新局接入开始后的界面回调。</param>
        public void StartNewGame(Action created)
        {
            if (!CanStartNewGame) { Feedback?.Invoke("请等待主持人连接同步后重试"); return; }
            StartCoroutine(StartNewGameRequest(created));
        }

        /// <summary>沿用本机网页接入地址，在原对局有效时提交创建请求。</summary>
        /// <param name="created">新局接入开始后的界面回调。</param>
        /// <returns>等待本机服务返回新席位的协程。</returns>
        private IEnumerator StartNewGameRequest(Action created)
        {
            Busy = true; Changed?.Invoke();
            var input = new SandboxServerNewGameInput { game_id = gameId, map_hash = mapHash, capture_layout_sha256 = SandboxCaptureLayout.ContentHash };
            yield return Request("POST", LocalLaunchOrigin() + "/api/local-new-game", JsonUtility.ToJson(input), null, bearer);
            var launch = responseCode == 200 ? ReadJson<SandboxServerLaunch>() : null;
            Busy = false;
            if (launch?.role == "host" && launch.game_id != input.game_id && Connect(launch.api_url, launch.game_id, launch.access_token))
            {
                FivepointAutomatic = false;
                created?.Invoke();
                yield break;
            }
            nextPoll = Time.realtimeSinceStartup + 1;
            Feedback?.Invoke(ReadJson<SandboxServerReceipt>()?.error?.message ?? "新对局暂未接入，请重试");
            Changed?.Invoke();
        }

        /// <summary>网页使用当前本机来源，编辑器使用默认本机接入地址。</summary>
        /// <returns>本机接入服务的 HTTP 来源。</returns>
        private static string LocalLaunchOrigin()
        {
            if (Uri.TryCreate(Application.absoluteURL, UriKind.Absolute, out Uri page)
                && page.Scheme == "http" && (page.Host == "127.0.0.1" || page.Host == "localhost"))
                return page.GetLeftPart(UriPartial.Authority);
            return "http://127.0.0.1:18766";
        }

        /// <summary>显式绑定单个席位，凭据只保留在当前进程内存。</summary>
        public bool Connect(string api, string targetGame, string accessToken)
        {
            if (Busy || HasPending) { Feedback?.Invoke("请先等待或核对原命令结果，再更换连接"); return false; }
            if (!Uri.TryCreate(api, UriKind.Absolute, out Uri address) || address.Scheme != "http"
                || (address.Host != "127.0.0.1" && address.Host != "localhost") || !string.IsNullOrEmpty(address.UserInfo)
                || !string.IsNullOrEmpty(address.Query) || !string.IsNullOrEmpty(address.Fragment)
                || address.AbsolutePath.TrimEnd('/') != "/api/v1" || !Guid.TryParse(targetGame, out _)
                || string.IsNullOrWhiteSpace(accessToken) || accessToken.Length > 256 || accessToken.Contains("\n") || accessToken.Contains("\r"))
            { Feedback?.Invoke("请填写本机 /api/v1 地址、有效对局 UUID 和席位令牌"); return false; }
            ConnectionGeneration++;
            endpoint = api.TrimEnd('/'); gameId = Guid.Parse(targetGame).ToString(); bearer = accessToken.Trim(); View = null; Healthy = false;
            ResetFivepointPlayback(null);
            StartCoroutine(Refresh());
            return true;
        }

        /// <summary>主动刷新以及断线后的重连始终从数据库有效头读取。</summary>
        public void RefreshNow() { if (!Busy && endpoint != null) StartCoroutine(Refresh()); }

        /// <summary>以原键和原正文核对未明确完成的命令，禁止自动改键重发。</summary>
        public void RetryPending() { if (!Busy && HasPending) StartCoroutine(Commit()); }

        /// <summary>记住玩家确认的部署操作，等原命令得到回执后按顺序提交。</summary>
        /// <param name="kind">放置兵营或新增单位的命令类型。</param>
        /// <param name="side">部署阵营。</param>
        /// <param name="unitType">兵营对应的兵种。</param>
        /// <param name="payload">点击时确定的坐标或新增数量。</param>
        public void SubmitDeployment(string kind, string side, string unitType, object payload)
        {
            if (!Healthy || View?.context == null || View.clock?.phase != "preparing")
            { Feedback?.Invoke("请在连接正常的准备阶段部署"); return; }
            int index = deploymentQueue.FindIndex(item => item.generation == ConnectionGeneration
                && item.branch == View.context.branch_id && item.kind == kind && item.side == side && item.unitType == unitType);
            var entry = (ConnectionGeneration, View.context.branch_id, kind, side, unitType, payload);
            if (kind == "spawn_from_barracks" && (index >= 0 || pendingCommandType == kind
                && submittingSpawn?.side == side && submittingSpawn.unit_type == unitType))
            { Feedback?.Invoke("出兵请求已接收，请等待本次结果"); return; }
            if (index >= 0) deploymentQueue[index] = entry;
            else deploymentQueue.Add(entry);
            if (!SubmitNextDeployment())
                Feedback?.Invoke(kind == "place_barracks" ? "已记住兵营落点，当前请求结束后自动放置" : "已记住出兵数量，当前请求结束后自动提交");
        }

        /// <summary>连接空闲后使用同一对局分支的最新快照提交一项部署。</summary>
        /// <returns>已处理一项排队操作时返回真。</returns>
        private bool SubmitNextDeployment()
        {
            if (deploymentQueue.Count == 0 || Busy || HasPending) return false;
            var entry = deploymentQueue[0];
            deploymentQueue.RemoveAt(0);
            if (!Healthy || ConnectionGeneration != entry.generation || View?.context?.branch_id != entry.branch
                || View?.clock?.phase != "preparing")
            { Feedback?.Invoke("连接、对局或阶段已变化，原部署已取消"); return true; }
            Feedback?.Invoke(entry.kind == "place_barracks" ? "正在校验兵营落点" : "正在提交出兵请求");
            submittingSpawn = entry.payload as SandboxServerBarracksSpawn;
            Command(entry.kind, entry.payload);
            return true;
        }

        /// <summary>提交严格类型的内部载荷，在收据明确之前不修改地图。</summary>
        public void Command(string kind, object payload = null, SandboxServerContext basis = null)
        {
            if (Busy && !HasPending && Healthy && View != null && basis == null && kind == "movement_order")
            {
                queuedMovementKind = kind; queuedMovementPayload = payload;
                Feedback?.Invoke("已接收移动目标，当前状态读取完成后立即提交"); return;
            }
            if (Busy || HasPending || !Healthy || View == null) { Feedback?.Invoke("同步尚未就绪或原命令待核对，请稍后重试"); return; }
            SandboxServerContext context = basis ?? (AuthorityView?.fivepoint != null ? AuthorityView.context : View.context);
            string head = JsonUtility.ToJson(new SandboxServerCommandHead { context = context, command_type = kind });
            pendingBody = head.Substring(0, head.Length - 1) + ",\"payload\":" + (payload == null ? "{}" : payload is SandboxBattleDraftPayload draft ? draft.ToJson() : JsonUtility.ToJson(payload)) + "}";
            pendingKey = Guid.NewGuid().ToString();
            pendingCommandType = kind;
            pendingBranchId = context.branch_id;
            commandReceiptUncertain = false;
            AddLog("提交命令 · " + kind, SandboxClientLogCategory.Command);
            StartCoroutine(Commit());
        }

        /// <summary>读取后端存档摘要，失败时保持当前页面状态不变。</summary>
        public void LoadSaves(Action<SandboxServerSaveList> completed, int offset = 0)
        {
            if (Busy || HasPending || !Healthy || View == null) { Feedback?.Invoke("同步尚未就绪，暂时不能读取后端存档"); completed?.Invoke(null); return; }
            StartCoroutine(LoadSavesRequest(completed, offset));
        }

        public void LoadArchives(Action<SandboxServerArchiveList> completed, int offset, string search, string phase)
        {
            if (Busy || HasPending || !Healthy || View == null) { completed?.Invoke(null); return; }
            StartCoroutine(ArchiveRequest("/archives?offset=" + offset + "&limit=20&search=" + Uri.EscapeDataString(search ?? "") + "&phase=" + phase, text => completed?.Invoke(text == null ? null : JsonUtility.FromJson<SandboxServerArchiveList>(text))));
        }

        /// <summary>主持人专属只读接口；复用串行GET，不创建命令/存档。</summary>
        public bool LoadBattleReplayIndex(Action<SandboxReplayIndex> completed)
        {
            if (Busy || HasPending || !Healthy || View?.role != "host" || View.manual_battle == null) return false;
            StartCoroutine(ArchiveRequest("/battle/rounds", text => completed?.Invoke(text == null ? null : ReadReplayJson<SandboxReplayIndex>(text))));
            return true;
        }
        public bool LoadBattleReplayRound(int number, Action<SandboxReplayResponse> completed)
        {
            if (Busy || HasPending || !Healthy || View?.role != "host" || View.manual_battle == null || number < 1 || number > 60) return false;
            StartCoroutine(ArchiveRequest("/battle/rounds/" + number, text => completed?.Invoke(text == null ? null : ReadReplayJson<SandboxReplayResponse>(text))));
            return true;
        }

        /// <summary>读取当前席位已结算的一帧，供阶段任务查看，不移动播放游标。</summary>
        /// <param name="step">已提交的完整步编号。</param>
        /// <param name="completed">读取结果；响应无效时返回空值。</param>
        /// <returns>是否已经开始读取。</returns>
        public bool LoadFivepointTaskFrame(int step, Action<SandboxFivepointView> completed)
        {
            var authority = AuthorityView;
            if (Busy || HasPending || !Healthy || authority?.fivepoint?.persistent_tasks != true
                || step < authority.fivepoint.playback_origin_step || step > authority.fivepoint.step) return false;
            StartCoroutine(ArchiveRequest("/fivepoint/frame?simulation_step=" + step, json =>
            {
                var frame = json == null ? null : ReadReplayJson<SandboxServerView>(json);
                if (frame != null) SandboxServerProjection.NormalizeMissingPlan(frame, json);
                bool valid = frame?.fivepoint?.step == step && frame.context?.branch_id == authority.context.branch_id
                    && frame.role == authority.role && SandboxServerProjection.Validate(frame, gameId, mapId, mapHash).Length == 0;
                completed(valid ? frame.fivepoint : null);
            }));
            return true;
        }

        private static T ReadReplayJson<T>(string text) where T : class
        {
            try { return JsonUtility.FromJson<T>(text); }
            catch (ArgumentException) { return null; }
        }

        /// <summary>读取当前席位指定单位的一次地图显示测试回执。</summary>
        /// <param name="unitId">本方已部署的单位编号。</param>
        /// <param name="completed">返回服务器回执；失败时传入空值。</param>
        public void PreviewDisplayReceipt(string unitId, Action<SandboxDisplayTestReceipt> completed)
        {
            if (Busy || HasPending || !Healthy) { completed(null); return; }
            StartCoroutine(ArchiveRequest("/preparation/receipt-preview?unit_id=" + Uri.EscapeDataString(unitId),
                json => completed(json == null ? null : ReadReplayJson<SandboxDisplayTestReceipt>(json))));
        }

        private IEnumerator ArchiveRequest(string path, Action<string> completed)
        {
            Busy = true; Changed?.Invoke();
            yield return Fetch("GET", path, null, null);
            string text = responseCode == 200 ? responseBody : null;
            if (text == null) Feedback?.Invoke(PublicError());
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
            if (text != null) completed(text);
            else completed(null);
            Changed?.Invoke();
        }

        /// <summary>事件预览绑定当时快照，调用方保留原依据用于提交。</summary>
        public void Preview(SandboxServerConditionInput condition, Action<SandboxServerPreview, SandboxServerContext> completed)
        {
            if (Busy || HasPending || !Healthy || View == null) { Feedback?.Invoke("请等待同步完成后重新预览"); return; }
            StartCoroutine(PreviewRequest(condition, completed));
        }

        /// <summary>预览测试兵营完整占地，不修改数据库状态。</summary>
        public void PreviewPreparation(SandboxServerPreparation input, Action<SandboxServerPreview, SandboxServerContext> completed)
        {
            if (Busy || HasPending || !Healthy || View == null) { Feedback?.Invoke("请等待同步后再预览兵营"); return; }
            StartCoroutine(PreparationRequest(input, completed));
        }

        private IEnumerator PreparationRequest(SandboxServerPreparation input, Action<SandboxServerPreview, SandboxServerContext> completed)
        {
            Busy = true;
            SandboxServerContext basis = View.context;
            yield return Fetch("POST", "/preparation/preview", JsonUtility.ToJson(new SandboxServerPreparationRequest { context = basis, preparation = input }), null);
            SandboxServerPreview preview = responseCode == 200 ? ReadJson<SandboxServerPreview>() : null;
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
            if (preview != null && preview.valid && !string.IsNullOrEmpty(preview.preview_token)) completed(preview, basis);
            else Feedback?.Invoke(PublicError());
        }

        /// <summary>按现实时间轮询，浏览器恢复前台时读取最新头，不自行补演示步。</summary>
        private void Update()
        {
            PlayBufferedFivepoint();
            if (SubmitNextDeployment()) return;
            if (automaticRole != null && endpoint == null && !Busy && Time.realtimeSinceStartup >= nextPoll)
            { StartCoroutine(AutomaticConnect()); return; }
            if (endpoint != null && !Busy && Time.realtimeSinceStartup >= nextPoll)
            {
                if (pendingBody != null) StartCoroutine(VerifyPending());
                else StartCoroutine(Refresh());
            }
        }

        private IEnumerator Refresh()
        {
            Busy = true;
            yield return Fetch("GET", "/view", null, null);
            PublishResponse();
            if (Healthy && AuthorityView?.fivepoint != null) yield return RefreshFivepointFrame();
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
            Changed?.Invoke();
            if (queuedMovementKind != null)
            {
                string kind = queuedMovementKind; object payload = queuedMovementPayload;
                queuedMovementKind = null; queuedMovementPayload = null;
                if (Healthy) Command(kind, payload);
                else Feedback?.Invoke("连接未恢复，移动目标未提交，请重试");
            }
            bool taskClock = AuthorityView?.fivepoint?.persistent_tasks == true && AuthorityView.fivepoint.phase == "running";
            if ((taskClock || FivepointAutomatic && AuthorityView?.role == "host") && Healthy && !Busy && !HasPending)
            {
                SandboxFivepointView current = AuthorityView.fivepoint;
                if (current?.phase == "technical_pause" || current?.phase == "finished") FivepointAutomatic = false;
                else if (taskClock && current.round_job_status == "failed") yield break;
                else if (current?.round_job_status == "failed")
                {
                    FivepointAutomatic = false;
                    Feedback?.Invoke(current.round_job_error ?? "轮次计算失败，请重试");
                }
                else if (CanPrepareFivepointRound(current))
                {
                    if (current.phase == "planning" && !current.planning_active && !current.planning_completed) PlanFivepoint();
                    else if ((current.phase == "paused" || current.phase == "running")
                        && current.round_job_status != "queued" && current.round_job_status != "running")
                        StartCoroutine(AdvanceFivepointRound());
                }
            }
        }

        private IEnumerator Commit()
        {
            Busy = true; Changed?.Invoke();
            yield return Fetch("POST", "/commands", pendingBody, pendingKey);
            long commandCode = responseCode;
            SandboxServerReceipt receipt = responseCode >= 200 && responseCode < 500 ? ReadJson<SandboxServerReceipt>() : null;
            if (responseCode == 0 || responseCode >= 500 || (responseCode >= 200 && responseCode < 300 && receipt?.status != "succeeded" && receipt?.status != "rejected"))
            {
                commandReceiptUncertain = true;
                Status = "命令结果待核对；正在自动查询原请求";
                AddLog("命令 " + pendingCommandType + " · 结果待核对 · HTTP " + commandCode, SandboxClientLogCategory.Command, true);
                Feedback?.Invoke(Status);
            }
            else
            {
                string commandType = pendingCommandType;
                bool succeeded = receipt?.status == "succeeded";
                string message = succeeded ? "后端已提交，正在读取保存后的状态" : PublicError();
                AddLog("命令 " + commandType + " · HTTP " + commandCode + " · "
                    + (succeeded ? "执行成功" : "失败 " + (receipt?.error?.code ?? "UNKNOWN") + " · " + message), SandboxClientLogCategory.Command, !succeeded);
                pendingBody = null; pendingKey = null; pendingBranchId = null;
                yield return Fetch("GET", "/view", null, null);
                PublishResponse();
                if (Healthy && AuthorityView?.fivepoint != null) yield return RefreshFivepointFrame();
                Feedback?.Invoke(message);
                LastCommandError = succeeded ? null : message;
                LastTaskReceipt = succeeded ? receipt.result : null;
                CommandFinished?.Invoke(commandType, succeeded);
                pendingCommandType = null;
            }
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1; Changed?.Invoke();
        }

        /// <summary>按原分支和幂等键查询超时命令的权威收据，不创建第二条命令。</summary>
        /// <returns>等待本机后端核对结果的协程。</returns>
        private IEnumerator VerifyPending()
        {
            Busy = true;
            yield return Fetch("GET", "/commands/by-request?origin_branch_id=" + Uri.EscapeDataString(pendingBranchId)
                + "&request_key=" + Uri.EscapeDataString(pendingKey), null, null);
            SandboxServerReceipt receipt = responseCode == 200 ? ReadJson<SandboxServerReceipt>() : null;
            if (receipt != null && (receipt.status == "succeeded" || receipt.status == "rejected"))
            {
                string commandType = pendingCommandType;
                bool succeeded = receipt.status == "succeeded";
                string message = succeeded ? "后端已确认命令，正在读取最新状态" : receipt.error?.message ?? "后端已拒绝命令";
                AddLog("命令 " + commandType + " · 核对完成 · "
                    + (succeeded ? "执行成功" : "失败 " + (receipt.error?.code ?? "UNKNOWN") + " · " + message), SandboxClientLogCategory.Command, !succeeded);
                pendingBody = null; pendingKey = null; pendingBranchId = null;
                yield return Fetch("GET", "/view", null, null);
                PublishResponse();
                if (Healthy && AuthorityView?.fivepoint != null) yield return RefreshFivepointFrame();
                Feedback?.Invoke(message);
                LastCommandError = succeeded ? null : message;
                LastTaskReceipt = succeeded ? receipt.result : null;
                CommandFinished?.Invoke(commandType, succeeded);
                pendingCommandType = null;
            }
            else Status = responseCode == 404 ? "原命令尚无收据；正在自动核对，可按原请求重试" : PublicError();
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1; Changed?.Invoke();
        }

        private IEnumerator LoadSavesRequest(Action<SandboxServerSaveList> completed, int offset)
        {
            Busy = true;
            Changed?.Invoke();
            yield return Fetch("GET", "/saves?offset=" + offset + "&limit=50", null, null);
            SandboxServerSaveList result = responseCode == 200 ? ReadJson<SandboxServerSaveList>() : null;
            if (result == null || result.items == null) { Feedback?.Invoke(PublicError()); result = null; }
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
            completed?.Invoke(result);
            Changed?.Invoke();
        }

        private IEnumerator PreviewRequest(SandboxServerConditionInput condition, Action<SandboxServerPreview, SandboxServerContext> completed)
        {
            Busy = true;
            SandboxServerContext basis = View.context;
            yield return Fetch("POST", "/conditions/preview", JsonUtility.ToJson(new SandboxServerPreviewRequest { context = basis, condition = condition }), null);
            if (responseCode == 200)
            {
                SandboxServerPreview preview = ReadJson<SandboxServerPreview>();
                if (preview != null && preview.valid && !string.IsNullOrEmpty(preview.preview_token)) completed(preview, basis);
                else Feedback?.Invoke("后端预览格式无效，请重新预览");
            }
            else Feedback?.Invoke(PublicError());
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
        }

        /// <summary>只读开战检查；不发送命令，不以配置存在代替真实模型连通。</summary>
        public bool CheckBattle(string mode, bool probeAi, Action<SandboxBattlePreflightResult, string> completed)
        {
            if (Busy || HasPending || !Healthy || View == null || View.role != "host" || (mode != "agent" && mode != "manual")) return false;
            StartCoroutine(BattlePreflightRequest(mode, probeAi, completed));
            return true;
        }

        private IEnumerator BattlePreflightRequest(string mode, bool probeAi, Action<SandboxBattlePreflightResult, string> completed)
        {
            Busy = true;
            var input = new SandboxBattlePreflightInput { mode = mode, probe_ai = probeAi, acknowledge_cost = probeAi };
            yield return Fetch("POST", "/battle/preflight", JsonUtility.ToJson(input), null);
            var result = responseCode == 200 ? ReadJson<SandboxBattlePreflightResult>() : null;
            string error = result?.checks == null || !result.read_only || result.mode != mode
                ? (responseCode == 200 ? "开战检查返回格式无效；未启动战斗。" : PublicError()) : null;
            Busy = false; nextPoll = Time.realtimeSinceStartup + 1;
            AddLog(error ?? "开战依赖检查完成（只读，未开战）", SandboxClientLogCategory.Connection, error != null);
            completed?.Invoke(error == null ? result : null, error);
        }

        [Serializable] private sealed class AgentTestInput { public string task; }
        [Serializable] private sealed class PointGameInput { public string text, unit_id, branch_id, request_id; }

        /// <summary>提交地图占点游戏输入，独立等待回执以保留正常视图轮询。</summary>
        /// <param name="text">玩家手写指令。</param>
        /// <param name="identity">本方选中的模型标识。</param>
        /// <param name="completed">请求结束时传回错误或空值。</param>
        /// <returns>等待游戏服务回执的协程。</returns>
        public IEnumerator SendPointGameText(string text, string identity, Action<string> completed)
        {
            var input = new PointGameInput { text = text, unit_id = identity, branch_id = AuthorityView.context.branch_id,
                request_id = Guid.NewGuid().ToString() };
            using (var request = new UnityWebRequest(endpoint + "/games/" + gameId + "/map-point-game", "POST"))
            {
                request.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(JsonUtility.ToJson(input)));
                request.downloadHandler = new DownloadHandlerBuffer();
                request.SetRequestHeader("Content-Type", "application/json");
                request.SetRequestHeader("Authorization", "Bearer " + bearer);
                request.timeout = 180; request.redirectLimit = 0;
                yield return request.SendWebRequest();
                completed(request.result == UnityWebRequest.Result.Success ? null :
                    ReadAgentTestReply<SandboxServerReceipt>(request.downloadHandler.text)?.error?.message ?? "连接中断，请核对地图状态。");
            }
        }
        [Serializable] public sealed class RollCallOrder { public string action, side, branch_id; public string[] unit_ids; }
        /// <summary>独立仓储测试的车辆、实交数量与两个仓库的结算回执。</summary>
        [Serializable] public sealed class WarehouseReceipt
        {
            public string side, branch_id, status, vehicle, reason;
            public int requested, delivered, source_before, source_after, destination_before, destination_after;
        }

        /// <summary>提交普通物资配送任务并验证回执所属席位和分支。</summary>
        /// <param name="task">用户输入的普通物资配送任务。</param>
        /// <param name="completed">返回仓库执行结果或失败原因。</param>
        /// <returns>等待仓储测试请求的协程。</returns>
        public IEnumerator RunWarehouseDelivery(string task, Action<WarehouseReceipt, string> completed)
        {
            var basis = AuthorityView;
            yield return PostAgentTest("warehouse-delivery", task, (body, error) => {
                if (error != null) { completed(null, error); return; }
                var receipt = ReadAgentTestReply<WarehouseReceipt>(body);
                if (receipt == null || receipt.side != basis.role || receipt.branch_id != basis.context.branch_id
                    || string.IsNullOrEmpty(receipt.status))
                { completed(null, "配送回执无效或与当前席位不符"); return; }
                completed(receipt, null);
            });
        }

        /// <summary>独立等待本方点名指令，让普通视图轮询继续刷新地图。</summary>
        /// <param name="task">用户输入的点名任务。</param>
        /// <param name="completed">返回当前分支的点名指令或可显示的错误。</param>
        public IEnumerator RollCall(string task, Action<RollCallOrder, string> completed)
        {
            var basis = AuthorityView;
            yield return PostAgentTest("roll-call", task, (body, error) => {
                if (error != null) { completed(null, error); return; }
                var order = ReadAgentTestReply<RollCallOrder>(body);
                if (order?.action != "roll_call" || order.side != basis.role || order.branch_id != basis.context.branch_id
                    || order.unit_ids == null || order.unit_ids.Length == 0)
                { completed(null, "点名响应与当前阵营或分支不符"); return; }
                completed(order, null);
            });
        }

        /// <summary>读取智能体测试接口返回的 JSON。</summary>
        /// <typeparam name="T">预期回执类型。</typeparam>
        /// <param name="body">接口响应正文。</param>
        /// <returns>解析后的回执，正文无效时返回空值。</returns>
        private static T ReadAgentTestReply<T>(string body) where T : class
        {
            try { return JsonUtility.FromJson<T>(body); }
            catch (ArgumentException) { return null; }
        }

        /// <summary>使用当前席位凭据等待一次独立测试请求。</summary>
        /// <param name="route">调用方固定的测试路由。</param>
        /// <param name="task">用户确认的中文指令。</param>
        /// <param name="completed">返回原始回执或可读错误。</param>
        /// <returns>等待服务器处理的协程。</returns>
        private IEnumerator PostAgentTest(string route, string task, Action<string, string> completed)
        {
            var basis = AuthorityView;
            if (!Healthy || basis?.fivepoint == null || (basis.role != "red" && basis.role != "blue"))
            { completed(null, "请先连接本方五点对局"); yield break; }
            using (var request = new UnityWebRequest(endpoint + "/games/" + gameId + "/agents/" + route, "POST"))
            {
                request.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(JsonUtility.ToJson(new AgentTestInput { task = task })));
                request.downloadHandler = new DownloadHandlerBuffer();
                request.timeout = 135;
                request.redirectLimit = 0;
                request.SetRequestHeader("Content-Type", "application/json");
                request.SetRequestHeader("Authorization", "Bearer " + bearer);
                yield return request.SendWebRequest();
                if (request.result != UnityWebRequest.Result.Success)
                {
                    var body = request.downloadHandler.text;
                    string detail = null;
                    if (!string.IsNullOrEmpty(body) && body.TrimStart().StartsWith("{"))
                    {
                        try { detail = JsonUtility.FromJson<SandboxServerReceipt>(body)?.error?.message; }
                        catch (ArgumentException) { }
                    }
                    completed(null, detail ?? ("请求失败 · " + (request.responseCode == 0 ? "连接中断或等待超时" : "HTTP " + request.responseCode)));
                    yield break;
                }
                completed(request.downloadHandler.text, null);
            }
        }

        private IEnumerator Fetch(string method, string path, string body, string requestKey)
        {
            yield return Request(method, endpoint + "/games/" + gameId + path, body, requestKey, bearer);
        }

        /// <summary>统一发送本机接入和已认证对局请求，凭据只进入请求头和当前内存。</summary>
        /// <param name="method">请求方法。</param>
        /// <param name="url">已确定的本机接口地址。</param>
        /// <param name="body">请求正文；读取请求可为空。</param>
        /// <param name="requestKey">命令幂等键；读取请求可为空。</param>
        /// <param name="accessToken">当前席位令牌；同源接入请求可为空。</param>
        /// <returns>等待网络响应的协程。</returns>
        private IEnumerator Request(string method, string url, string body, string requestKey, string accessToken)
        {
#if UNITY_WEBGL && !UNITY_EDITOR
            webComplete = false; webSequence++;
            SandboxBackendFetch(gameObject.name, webSequence, url, method, accessToken ?? "", body ?? "", requestKey ?? "");
            float deadline = Time.realtimeSinceStartup + 12;
            while (!webComplete && Time.realtimeSinceStartup < deadline) yield return null;
            if (!webComplete) { responseCode = 0; responseBody = string.Empty; }
#else
            using (var handler = new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
            using (var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(10) })
            using (var request = new HttpRequestMessage(new HttpMethod(method), url))
            {
                if (!string.IsNullOrEmpty(accessToken)) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", accessToken);
                if (string.IsNullOrEmpty(accessToken) || url.EndsWith("/api/local-new-game", StringComparison.Ordinal))
                    request.Headers.TryAddWithoutValidation("Origin", new Uri(url).GetLeftPart(UriPartial.Authority));
                if (body != null) request.Content = new StringContent(body, Encoding.UTF8, "application/json");
                if (requestKey != null) request.Headers.Add("Idempotency-Key", requestKey);
                var sending = client.SendAsync(request);
                while (!sending.IsCompleted) yield return null;
                if (sending.IsFaulted || sending.IsCanceled) { responseCode = 0; responseBody = string.Empty; yield break; }
                using (HttpResponseMessage response = sending.Result)
                {
                    responseCode = (long)response.StatusCode;
                    var reading = response.Content.ReadAsStringAsync();
                    while (!reading.IsCompleted) yield return null;
                    responseBody = reading.IsFaulted || reading.IsCanceled ? string.Empty : reading.Result;
                    if (reading.IsFaulted || reading.IsCanceled) responseCode = 0;
                }
            }
#endif
        }

        /// <summary>浏览器原生网络回调只接受当前请求序号，忽略晚到的旧响应。</summary>
        [UnityEngine.Scripting.Preserve]
        public void ReceiveBackendResponse(string json)
        {
#if UNITY_WEBGL && !UNITY_EDITOR
            SandboxBrowserReply reply = JsonUtility.FromJson<SandboxBrowserReply>(json);
            if (reply == null || reply.sequence != webSequence) return;
            responseCode = reply.code; responseBody = reply.body; webComplete = true;
#endif
        }

        private void PublishResponse()
        {
            if (responseCode != 200)
            {
                Healthy = false; Status = PublicError();
                if (lastConnectionIssue != Status) { lastConnectionIssue = Status; AddLog("状态读取失败 · HTTP " + responseCode + " · " + Status, SandboxClientLogCategory.Connection, true); }
                if (responseCode == 401 || responseCode == 403 || responseCode == 404)
                {
                    View = null;
                    ResetFivepointPlayback(null);
                }
                if (responseCode == 401 && automaticRole != null && !HasPending)
                { endpoint = null; bearer = null; gameId = null; }
                return;
            }
            SandboxServerView candidate = ReadJson<SandboxServerView>();
            string failure = SandboxServerProjection.Validate(candidate, gameId, mapId, mapHash);
            bool wasHealthy = Healthy;
            Healthy = failure.Length == 0;
            if (!Healthy)
            {
                Status = failure;
                if (lastConnectionIssue != Status) { lastConnectionIssue = Status; AddLog("状态校验失败 · " + Status, SandboxClientLogCategory.Connection, true); }
                return;
            }
            if (candidate.fivepoint == null)
            {
                if (AuthorityView?.fivepoint != null) ResetFivepointPlayback(null);
                View = candidate;
            }
            else if (AuthorityView?.fivepoint == null || AuthorityView.context.branch_id != candidate.context.branch_id)
            {
                ResetFivepointPlayback(candidate);
                View = null;
            }
            AuthorityView = candidate;
            Status = HasPending ? "后端已同步；原命令结果仍待核对" : "已连接后端 · PostgreSQL 已持久化";
            lastConnectionIssue = null;
            if (!wasHealthy) AddLog("后端连接正常 · 状态已同步", SandboxClientLogCategory.Connection);
        }

        /// <summary>切换连接时只保留已播放步数，新席位重新读取自己的画面。</summary>
        /// <param name="candidate">通过校验的新视图，断开连接时为空。</param>
        private void ResetFivepointPlayback(SandboxServerView candidate)
        {
            if (AuthorityView?.fivepoint != null)
            {
                previousPlaybackKey = PlaybackPositionKey(AuthorityView);
                previousPlayedStep = fivepointPlayback.PlayedStep;
            }
            AuthorityView = candidate;
            fivepointFrames.Clear();
            fivepointSeekStep = null;
            segmentTarget = null;
            int origin = candidate?.fivepoint?.playback_origin_step ?? 0;
            int played = origin;
            if (candidate?.fivepoint != null)
            {
                string key = PlaybackPositionKey(candidate);
                if (key == previousPlaybackKey) played = previousPlayedStep;
                else if (candidate.fivepoint.persistent_tasks)
                {
                    if (PlayerPrefs.HasKey(key)) played = PlayerPrefs.GetInt(key);
                    else
                    {
                        // 旧版按席位保存，首次升级沿用本分支已观看的最远完整步。
                        played = Mathf.Max(origin, PlayerPrefs.GetInt(key + ".red"), PlayerPrefs.GetInt(key + ".blue"),
                            PlayerPrefs.GetInt(key + ".host"));
                    }
                }
                played = Mathf.Clamp(played, origin, candidate.fivepoint.step);
            }
            fivepointPlayback.Reset(candidate?.context?.branch_id, played);
        }

        /// <summary>红方、蓝方和主持人共用同一对局分支的播放位置。</summary>
        /// <param name="view">已校验的席位视图。</param>
        /// <returns>仅由对局和分支标识组成的播放位置存储键。</returns>
        private static string PlaybackPositionKey(SandboxServerView view)
            => $"fivepoint.played.{view.context.game_id}.{view.context.branch_id}";

        private int BufferedThrough()
        {
            int step = fivepointPlayback.PlayedStep;
            int next = AuthorityView.fivepoint.NextFrameStep(step);
            while (fivepointFrames.ContainsKey(next))
            {
                step = next;
                next = AuthorityView.fivepoint.NextFrameStep(step);
            }
            return step;
        }

        private void PlayBufferedFivepoint()
        {
            if (AuthorityView?.fivepoint == null || FivepointSeekPending) return;
            double now = Time.realtimeSinceStartupAsDouble;
            if (View?.fivepoint == null)
            {
                if (AuthorityView.fivepoint.persistent_tasks)
                    fivepointPlayback.ObservePlayback(now, AuthorityView.fivepoint.phase == "running", true, false);
                return;
            }
            int bufferedThrough = BufferedThrough();
            int step = fivepointPlayback.TargetStep(AuthorityView, now, bufferedThrough);
            bool changed = step != View.fivepoint.step;
            if (changed && fivepointFrames.TryGetValue(step, out SandboxServerView frame))
            {
                fivepointFrames.Remove(View.fivepoint.step);
                View = frame;
                fivepointPlayback.ConfirmFrame(frame.context.branch_id, step);
                PersistFivepointPlayback();
                fivepointPlayback.TargetStep(AuthorityView, now, bufferedThrough);
            }
            if (step == AuthorityView.fivepoint.step && IsFivepointFinished(AuthorityView) && !IsFivepointFinished(View))
            {
                View = AuthorityView;
                changed = true;
            }
            SandboxServerView next = null;
            if (fivepointPlayback.Rate > 0) fivepointFrames.TryGetValue(AuthorityView.fivepoint.NextFrameStep(fivepointPlayback.PlayedStep), out next);
            if (AuthorityView.fivepoint.persistent_tasks)
            {
                bool active = AuthorityView.fivepoint.phase == "running" ||
                    (IsFivepointFinished(AuthorityView) && !IsFivepointFinished(View));
                bool moving = next?.movement_paths != null &&
                    Array.Exists(next.movement_paths, path => path?.points != null && path.points.Length > 1);
                fivepointPlayback.ObservePlayback(now, active, next == null, moving);
            }
            if (changed || segmentTarget != next)
            {
                segmentTarget = next;
                Changed?.Invoke();
            }
        }

        private static bool IsFivepointFinished(SandboxServerView frame)
            => !string.IsNullOrEmpty(frame?.fivepoint?.result?.reason);

        private void PersistFivepointPlayback()
        {
            if (!AuthorityView.fivepoint.persistent_tasks) return;
            PlayerPrefs.SetInt(PlaybackPositionKey(AuthorityView), fivepointPlayback.PlayedStep);
            PlayerPrefs.Save();
        }

        /// <summary>安排从已结算的轮次重新读取本席位的播放画面。</summary>
        /// <param name="round">从一开始编号的起始轮。</param>
        public void SeekFivepointRound(int round)
        {
            if (!Healthy || View?.fivepoint?.control_mode != "auto" || AuthorityView?.fivepoint?.control_mode != "auto"
                || View.context?.branch_id != AuthorityView.context?.branch_id || FivepointSeekPending) return;
            if (!SandboxFivepointPlayback.TryRoundStart(AuthorityView.fivepoint, round, out int step))
            {
                Feedback?.Invoke("该轮还没有可播放的结果");
                return;
            }
            fivepointSeekStep = step;
            nextPoll = 0;
            Changed?.Invoke();
        }

        /// <summary>修改本机对局动画的观看倍率。</summary>
        /// <param name="speed">从下一段动画开始使用的倍率。</param>
        public void SetFivepointPlaybackSpeed(double speed)
        {
            if (View?.fivepoint?.control_mode == "auto" && fivepointPlayback.SelectSpeed(speed)) Changed?.Invoke();
        }

        private bool CanPrepareFivepointRound(SandboxFivepointView current)
            => current != null && fivepointPlayback.PlayedStep <= current.step
                && (current.control_mode == "auto" || current.step / 12 <= fivepointPlayback.PlayedStep / 12 + 1);

        /// <summary>一次预取本轮尚未缓存的角色投影，最多保留当前轮及下一轮。</summary>
        private IEnumerator RefreshFivepointFrame()
        {
            SandboxServerView authority = AuthorityView;
            int? seek = fivepointSeekStep;
            int playedStep = seek ?? fivepointPlayback.PlayedStep;
            int first = seek.HasValue || View == null ? playedStep : authority.fivepoint.NextFrameStep(BufferedThrough());
            int roundEnd = first == 0 ? 0 : ((first - 1) / 12 + 1) * 12;
            if (first > authority.fivepoint.step)
            {
                if (seek.HasValue)
                {
                    Status = "该轮还没有可播放的结果";
                    CompleteFailedFivepointSeek(seek);
                }
                yield break;
            }
            if (roundEnd > (playedStep / 12 + 2) * 12) yield break;
            if (View != null && roundEnd > authority.fivepoint.step && !IsFivepointFinished(authority)) yield break;
            string branch = authority.context.branch_id;
            yield return Fetch("GET", "/fivepoint/round-frames?branch_id=" + branch + "&from_step=" + first, null, null);
            var batch = responseCode == 200 ? ReadJson<SandboxFivepointFrameBatch>() : null;
            int last = Math.Min(authority.fivepoint.step, roundEnd);
            int expected = 0;
            for (int cursor = first; cursor <= last; cursor = authority.fivepoint.NextFrameStep(cursor)) expected++;
            if (batch?.branch_id != branch || batch?.frames == null ||
                batch.frames.Length != expected)
            {
                Status = "播放数据读取失败，保留已确认画面";
                CompleteFailedFivepointSeek(seek);
                yield break;
            }
            int expectedStep = first;
            for (int index = 0; index < batch.frames.Length; index++, expectedStep = authority.fivepoint.NextFrameStep(expectedStep))
            {
                SandboxServerView frame = batch.frames[index];
                if (frame?.fivepoint?.step != expectedStep || frame.context?.branch_id != branch || frame.role != authority.role
                    || SandboxServerProjection.Validate(frame, gameId, mapId, mapHash).Length != 0)
                {
                    Status = "播放数据校验失败，保留已确认画面";
                    CompleteFailedFivepointSeek(seek);
                    yield break;
                }
            }
            if (seek.HasValue)
            {
                fivepointSeekStep = null;
                fivepointFrames.Clear();
                segmentTarget = null;
                fivepointPlayback.Reset(branch, playedStep);
                View = batch.frames[0];
                FivepointSeekRevision++;
                PersistFivepointPlayback();
            }
            foreach (SandboxServerView frame in batch.frames) fivepointFrames[frame.fivepoint.step] = frame;
            if (View == null) View = fivepointFrames[playedStep];
        }

        private void CompleteFailedFivepointSeek(int? seek)
        {
            if (!seek.HasValue) return;
            fivepointSeekStep = null;
            Feedback?.Invoke(Status);
        }

        /// <summary>主持人从已提交的权威状态发起共同规划。</summary>
        public void PlanFivepoint()
        {
            if (Busy || HasPending || !Healthy || AuthorityView?.fivepoint == null || AuthorityView.role != "host") return;
            StartCoroutine(RequestFivepointPlan());
        }

        /// <summary>切换主持人的连续计算；停止后不再发起新轮，已提交事实保留。</summary>
        public void ToggleFivepointAutomatic()
        {
            FivepointAutomatic = !FivepointAutomatic;
            nextPoll = 0;
            Changed?.Invoke();
        }

        /// <summary>主持人请求计算当前轮剩余完整步。</summary>
        public void ProduceFivepointRound()
        {
            if (Busy || HasPending || !Healthy || AuthorityView?.fivepoint == null || AuthorityView.role != "host") return;
            StartCoroutine(AdvanceFivepointRound());
        }

        /// <summary>按当前播放位置请求生产一轮，服务器逐步保存且不越过共同边界。</summary>
        /// <returns>等待该轮原子步骤完成的协程。</returns>
        private IEnumerator AdvanceFivepointRound()
        {
            Busy = true;
            string body = "{\"context\":" + JsonUtility.ToJson(AuthorityView.context)
                + ",\"played_second\":" + fivepointPlayback.PlayedStep * 5 + "}";
            yield return Fetch("POST", "/fivepoint/advance-round", body, null);
            SandboxFivepointProductionResult result = responseCode == 202 ? ReadJson<SandboxFivepointProductionResult>() : null;
            if (result?.status != "queued" && result?.status != "running")
            { FivepointAutomatic = false; Feedback?.Invoke(PublicError()); }
            Busy = false; nextPoll = 0;
        }

        /// <summary>提交共同轮启动请求，再读取服务器确认状态。</summary>
        /// <returns>等待共同轮登记完成的协程。</returns>
        private IEnumerator RequestFivepointPlan()
        {
            Busy = true;
            string body = "{\"context\":" + JsonUtility.ToJson(AuthorityView.context)
                + ",\"played_second\":" + fivepointPlayback.PlayedStep * 5 + "}";
            yield return Fetch("POST", "/fivepoint/planning", body, null);
            if (responseCode != 202) Feedback?.Invoke(PublicError());
            Busy = false; nextPoll = 0;
        }

        private string PublicError()
        {
            if (responseCode == 0) return "无法连接后端；保留上次确认状态，写入已停用";
            if (responseCode >= 500) return "后端暂未完成请求，请刷新或核对原命令";
            SandboxServerReceipt result = ReadJson<SandboxServerReceipt>();
            return result?.error?.message ?? "请求未完成，请检查席位、状态与后端服务";
        }

        /// <summary>集中处理格式错误，不将原始响应或私有字段输出到日志。</summary>
        private T ReadJson<T>() where T : class
        {
            try
            {
                T result = JsonUtility.FromJson<T>(responseBody);
                if (result is SandboxServerView view) SandboxServerProjection.NormalizeMissingPlan(view, responseBody);
                if (result is SandboxFivepointFrameBatch batch && batch.frames != null)
                {
                    // 按单帧规则还原批量响应中缺失的可选字段，再交由调用方逐帧校验。
                    foreach (SandboxServerView frame in batch.frames)
                        SandboxServerProjection.NormalizeMissingPlan(frame, responseBody);
                }
                return result;
            }
            catch (ArgumentException) { return null; }
        }
    }
}
