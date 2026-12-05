using System;
using System.Globalization;

namespace Qiongtu.Sandbox
{
    /// <summary>五点完整步的角色投影，所有显示数据必须来自同一帧。</summary>
    [Serializable] public sealed class SandboxFivepointView
    {
        public string rule_version, phase, control_mode, planning_source, planning_candidate_json;
        public string dispatch_summary, dispatch_json;
        public string round_job_status, round_job_error;
        public SandboxMinuteTiming last_segment;
        public SandboxRoundCalculation[] round_calculations;
        public int step, second, playback_origin_step, settlement_seconds, settlement_origin_step;

        /// <summary>根据本局切换边界定位下一张已结算快照，兼容历史五秒回放。</summary>
        public int NextFrameStep(int previous) => previous + (settlement_seconds == 10 && previous >= settlement_origin_step ? 2 : 1);
        public bool planning_active, planning_completed, persistent_tasks;
        public SandboxUnitAssignment[] unit_assignments, pending_assignments;
        public SandboxTaskEvent[] task_events;
        public string[] waiting_sides;
        public SandboxFivepointPoint[] points;
        public SandboxFieldDelivery[] field_deliveries;
        public SandboxPointRelay[] point_relays;
        public SandboxFivepointContact[] display_contacts;
        public SandboxReconSample[] recon_samples;
        public SandboxFivepointTask[] own_tasks;
        public SandboxFivepointTask[] planning_candidate;
        public SandboxFivepointScore own_score;
        public SandboxFivepointResources own_resources;
        public SandboxFivepointControl public_control;
        public SandboxFivepointResult result;

        /// <summary>把精确分数转换成显示文字，不以显示舍入参与胜负计算。</summary>
        /// <param name="value">服务端有理数字符串。</param>
        /// <returns>保留两位小数的显示值，非法或缺失值显示未知。</returns>
        public static string Display(string value)
        {
            if (string.IsNullOrEmpty(value)) return "未知";
            string[] parts = value.Split('/');
            if (parts.Length > 2 || !double.TryParse(parts[0], NumberStyles.Float, CultureInfo.InvariantCulture, out double numerator)) return "未知";
            double denominator = 1;
            if (parts.Length == 2 && (!double.TryParse(parts[1], NumberStyles.Float, CultureInfo.InvariantCulture, out denominator) || denominator == 0)) return "未知";
            double result = numerator / denominator;
            return double.IsNaN(result) || double.IsInfinity(result) ? "未知" : result.ToString("0.00", CultureInfo.InvariantCulture);
        }
    }

    /// <summary>五点归属及本方合法可见的阶段进度。</summary>
    [Serializable] public sealed class SandboxFivepointPoint { public string point_id, owner, candidate, layer; public float[] xy; public int progress; public float residence_seconds; public bool contested; }
    /// <summary>本方在同一公开据点的接力回执，时间均为该局的仿真秒。</summary>
    [Serializable] public sealed class SandboxPointRelay
    {
        public string point_id, recon_id, ground_id, support_id, category, amount;
        public int recon_second, ground_second, support_second;
    }
    /// <summary>本播放步已经扣账的野外补给，数量保留服务端精确值。</summary>
    [Serializable] public sealed class SandboxFieldDelivery
    {
        public string source_id, target_id, category, amount;

        /// <summary>生成与资源变动方向一致的地图标签。</summary>
        /// <param name="receiving">接收单位为真，保障车库存为假。</param>
        /// <returns>资源名称及实际增减量。</returns>
        public string Caption(bool receiving)
        {
            string resource = category == "hp" ? (receiving ? "耐久" : "维修材料")
                : category == "energy" ? "能源" : category == "test_energy" ? "试走能源" : "弹药";
            return receiving ? resource + " +" + amount : resource + "库存 −" + amount;
        }
    }
    /// <summary>合法观察或冻结历史中的目标；历史标记不得跟随隐藏单位移动。</summary>
    [Serializable] public sealed class SandboxFivepointContact { public string unit_id, unit_type, hp; public float x, z; public int observed_second; public bool current; }
    /// <summary>本机在当前游戏步的观察结果，仅用于本方席位回放。</summary>
    [Serializable] public sealed class SandboxReconSample
    {
        public string unit_id;
        public bool observing;
        public float radius_m;
        public string[] contact_ids;
    }
    /// <summary>当前观看席位在该历史帧可读的单位任务记录。</summary>
    [Serializable] public sealed class SandboxTaskEvent
    {
        public string kind, unit_id, task_id, reason;
        public double second;
    }
    /// <summary>本轮最近一次规划及规则作业的真实处理耗时。</summary>
    [Serializable] public sealed class SandboxRoundCalculation
    {
        public int round;
        public string status;
        public string calculation_stage;
        public int step_end_second, step_seconds;
        public double elapsed_seconds, active_since;
    }

    /// <summary>上一段的游戏时间范围和后台计算的实际耗时。</summary>
    [Serializable] public sealed class SandboxMinuteTiming
    {
        public int start_second, end_second;
        public double compute_seconds;
    }
    /// <summary>玩家已接收的单位任务及其生效边界。</summary>
    [Serializable] public sealed class SandboxUnitAssignment
    {
        public string task_id, unit_id, task_text, superseded_by, status_text;
        public int effective_second;
        public int received_count;
    }
    /// <summary>实际任务状态，完成由后端事实判定。</summary>
    [Serializable] public sealed class SandboxFivepointTask { public string task_id, unit_id, status, reason; public int active_steps; }
    /// <summary>精确分项得分，不复用旧七点比分结构。</summary>
    [Serializable] public sealed class SandboxFivepointScore { public string control, destruction, resource, total; }
    /// <summary>本方余额，敌方库存不得进入此投影。</summary>
    [Serializable] public sealed class SandboxFivepointResources { public string energy, ammo, material; }
    /// <summary>双方公开占点分。</summary>
    [Serializable] public sealed class SandboxFivepointControl { public string red, blue; }
    /// <summary>正式终局的双方完整得分。</summary>
    [Serializable] public sealed class SandboxFivepointScores { public SandboxFivepointScore red, blue; }
    /// <summary>与播放时刻一致的终局事实；提前权威终局不提前显示。</summary>
    [Serializable] public sealed class SandboxFivepointResult { public string winner, reason; public int second; public SandboxFivepointScores scores; }
    /// <summary>本方明确采用或驳回服务器保存的当前候选。</summary>
    [Serializable] public sealed class SandboxFivepointDecision { public int expected_step; public string decision = "adopt"; public bool use_candidate; }
    /// <summary>本方玩家为所选单位填写的一条公开据点指令。</summary>
    [Serializable] public sealed class SandboxPointCommand { public string unit_id, text; }
    /// <summary>绑定当前共同规划步的完整本方据点方案。</summary>
    [Serializable] public sealed class SandboxPointPlan { public int expected_step; public SandboxPointCommand[] point_commands; }
    /// <summary>准备阶段明确冻结人工确认或自动模式。</summary>
    [Serializable] public sealed class SandboxFivepointEnable { public string control_mode; public bool persistent_tasks; }
    /// <summary>持久化轮次任务的登记回执。</summary>
    [Serializable] public sealed class SandboxFivepointProductionResult { public string job_id, status; }
    /// <summary>同一角色、同一分支的一段连续完整步。</summary>
    [Serializable] public sealed class SandboxFivepointFrameBatch { public string branch_id; public SandboxServerView[] frames; }
}
