namespace Qiongtu.Sandbox
{
    /// <summary>只消费完整确认步的观看游标，计算进度与观看进度分离。</summary>
    public sealed class SandboxFivepointPlayback
    {
        private string branch;
        private double nextBoundary = double.PositiveInfinity;
        private int pendingStep = -1;
        public int PlayedStep { get; private set; }
        public double Rate { get; private set; }
        public double SelectedSpeed { get; private set; } = 1;
        private double lastSample = double.NaN, activeSeconds, currentWait;
        private bool wasWaiting;
        public double WaitingSeconds { get; private set; }
        public double LongestWait { get; private set; }
        public double FirstMovingTraceSeconds { get; private set; } = -1;

        /// <summary>取得当前分支有可播放时段的最后一轮，提前终局可包含最后一段。</summary>
        /// <param name="view">后端已提交的五点状态。</param>
        /// <returns>可播放的最后一轮，无可播放时段时为零。</returns>
        public static int LastPlayableRound(SandboxFivepointView view)
        {
            if (view == null || view.step <= view.playback_origin_step) return 0;
            return (view.step + (!string.IsNullOrEmpty(view.result?.reason) ? 11 : 0)) / 12;
        }

        /// <summary>校验轮次并定位当前分支可用的起始帧。</summary>
        /// <param name="view">后端已提交的五点状态。</param>
        /// <param name="round">从一开始编号的轮次。</param>
        /// <param name="step">所选轮次在本分支的首个完整步。</param>
        /// <returns>轮次已有可播放时段时为真。</returns>
        public static bool TryRoundStart(SandboxFivepointView view, int round, out int step)
        {
            step = 0;
            if (view == null || round <= view.playback_origin_step / 12 || round > LastPlayableRound(view)) return false;
            step = System.Math.Max((round - 1) * 12, view.playback_origin_step);
            return step < view.step;
        }

        /// <summary>为尚未开始的动画段设置倍速，已开始的片段按当前节奏播完。</summary>
        /// <param name="speed">允许的观看倍率。</param>
        /// <returns>倍率有效并已接受时为真。</returns>
        public bool SelectSpeed(double speed)
        {
            if (speed != .5 && speed != 1 && speed != 2 && speed != 4) return false;
            SelectedSpeed = speed;
            return true;
        }

        /// <summary>按本席位单调时钟累计可播放与缺帧区间，排除主持人暂停的时间。</summary>
        /// <param name="now">客户端现实时间。</param>
        /// <param name="active">当前是否正在观看运行或尚未播完的对局。</param>
        /// <param name="waiting">当前播放是否因为缺少完整段而等待。</param>
        /// <param name="moving">是否已向该席位提供有位移的下一帧轨迹。</param>
        public void ObservePlayback(double now, bool active, bool waiting, bool moving)
        {
            if (!double.IsNaN(lastSample))
            {
                double elapsed = System.Math.Max(0, now - lastSample);
                activeSeconds += elapsed;
                if (wasWaiting)
                {
                    WaitingSeconds += elapsed;
                    currentWait += elapsed;
                    LongestWait = System.Math.Max(LongestWait, currentWait);
                }
            }
            if (active && moving && FirstMovingTraceSeconds < 0) FirstMovingTraceSeconds = activeSeconds;
            wasWaiting = active && waiting;
            if (!wasWaiting) currentWait = 0;
            lastSample = active ? now : double.NaN;
        }

        /// <summary>在新分支清空旧观看进度，禁止继承旧分支未来画面。</summary>
        /// <param name="branchId">当前有效分支标识。</param>
        /// <param name="originStep">恢复分支的最后完整步，初始对局为零。</param>
        public void Reset(string branchId, int originStep = 0)
        {
            branch = branchId; PlayedStep = originStep;
            Rate = 0; nextBoundary = double.PositiveInfinity;
            pendingStep = -1;
            lastSample = double.NaN;
            activeSeconds = currentWait = WaitingSeconds = LongestWait = 0;
            wasWaiting = false;
            FirstMovingTraceSeconds = -1;
        }

        /// <summary>完整轮已缓冲时按正常速度播放，提前终局可以直接排空。</summary>
        /// <param name="authority">当前已提交权威视图。</param>
        /// <param name="now">本机单调现实时间。</param>
        /// <param name="bufferedThrough">客户端连续缓存到的最后完整步。</param>
        /// <returns>本次应显示的完整步编号。</returns>
        public int TargetStep(SandboxServerView authority, double now, int bufferedThrough)
        {
            if (branch != authority.context.branch_id) Reset(authority.context.branch_id, authority.fivepoint.playback_origin_step);
            if (pendingStep >= 0) return pendingStep;
            int available = System.Math.Min(authority.fivepoint.step, bufferedThrough);
            bool finished = authority.fivepoint.result != null && !string.IsNullOrEmpty(authority.fivepoint.result.reason);
            int roundEnd = (PlayedStep / 12 + 1) * 12;
            if (available <= PlayedStep || (available < roundEnd && !(finished && available == authority.fivepoint.step)))
                return PlayedStep;
            if (double.IsPositiveInfinity(nextBoundary))
            {
                Rate = SelectedSpeed;
                nextBoundary = now + (authority.fivepoint.NextFrameStep(PlayedStep) - PlayedStep) * 5 / Rate;
            }
            if (now >= nextBoundary && PlayedStep < available)
            {
                pendingStep = authority.fivepoint.NextFrameStep(PlayedStep);
                return pendingStep;
            }
            return PlayedStep;
        }

        /// <summary>只有完整步播放结束且缓存帧匹配时才推进游标。</summary>
        /// <param name="branchId">已校验帧所属分支。</param>
        /// <param name="step">已显示的完整步。</param>
        public void ConfirmFrame(string branchId, int step)
        {
            if (branchId != branch || step != pendingStep) return;
            PlayedStep = step;
            pendingStep = -1;
            Rate = 0;
            nextBoundary = double.PositiveInfinity;
        }
    }
}
