using System;

namespace Qiongtu.Sandbox
{
    [Serializable]
    public sealed class SandboxBattlePreflightInput
    {
        public string mode;
        public bool probe_ai;
        public bool acknowledge_cost;
    }

    [Serializable]
    public sealed class SandboxBattleDependencyCheck
    {
        public string key, category, name, status, message;
    }

    [Serializable]
    public sealed class SandboxBattlePreflightResult
    {
        public string mode, context_token, preflight_token;
        public SandboxBattleDependencyCheck[] checks;
        public bool ready, manual_fallback_available, can_start, read_only;
    }

    /// <summary>使用当前检查凭证冻结对局的操作模式。</summary>
    [Serializable]
    public sealed class SandboxBattleStartInput
    {
        public string control_mode, preflight_token;
        public bool persistent_tasks;
    }
}
