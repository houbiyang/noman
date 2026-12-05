"use strict";

const byId = id => document.getElementById(id);
const roles = {recon: "侦察组", ground: "坦克组", support: "保障组"};
const teams = {red: "红方", blue: "蓝方", host: "主持人"};
const resources = {energy: "补能", ammo: "补弹", hp: "维修"};
const actions = {
    wait: "待命", move: "移动", attack: "攻击", move_attack: "移动并交战", takeoff: "起飞",
    land: "降落", service: "补给", camp: "进驻兵营", observe: "观察", capture: "占点",
    hold: "驻留", patrol: "巡逻"
};
const duties = {
    recon: "起飞后在视野范围内观察，可降落接受保障。",
    ground: "移动至指定点位，停车驻留并争取控制分。",
    support: "为停驻的友方补能、补弹或维修，也可驻留占点。"
};
const labels = {run: "连续运行", stop: "停止连续运行", "retry-plan": "重试共同规划", "retry-round": "重试本轮计算"};
const rounds = new Map();
const receipts = new Map();
const shots = new Map();
let currentScope = "";
let currentSecond = -1;
let lastPayload = "";
let liveState = null;
let historyUnavailable = false;
let calculationTimer = null;
const calculationLabels = {
    planning: "智能体规划中", planned: "规划完成，等待规则计算", queued: "规则计算排队中",
    simulating: "规则计算中", completed: "计算完成", planning_failed: "规划失败，等待重试",
    simulation_failed: "规则计算失败，等待重试", interrupted: "计算已中断"
};

function node(tag, style, value = "") {
    const item = document.createElement(tag);
    item.className = style;
    item.textContent = value;
    return item;
}

/** 将回执里的精确数值转换为界面显示值。 */
function amount(value) {
    if (value == null || value === "") return "—";
    const [numerator, denominator = 1] = String(value).split("/");
    const number = Number(numerator) / Number(denominator);
    return Number.isFinite(number) ? number.toFixed(2) : "—";
}

function text(id, value) {
    const target = byId(id);
    if (target.textContent !== value) target.textContent = value;
}

function lines(id, entries, fallback) {
    byId(id).replaceChildren(...(entries.length ? entries : [fallback]).map(line => node("p", "log", line)));
}

/** 按当前播放席位分组，保留指挥实际签发的单位、目标和动作。 */
function describeTask(task, name, points) {
    const order = task.order ?? {};
    const destination = order.destination?.xy ?? order.waypoints?.at(-1)?.xy;
    const point = Array.isArray(destination) ? points.find(item =>
        item.xy?.[0] === destination[0] && item.xy?.[1] === destination[1] &&
        item.layer === (order.destination?.layer ?? order.waypoints?.at(-1)?.layer)) : null;
    const target = task.target_point_id || order.target_id || order.camp_id || point?.point_id ||
        (destination ? "(" + destination.join(", ") + ")" : "");
    return [name(task.unit_id), order.action === "service" ? resources[order.category] || actions.service :
        actions[order.action] || order.action, target].filter(Boolean).join(" ");
}

/** 渲染独立验证台的卡片结构，数据取自同一场沙盘的当前席位投影。 */
window.renderQiongtuBoard = function (payload) {
    if (payload === lastPayload) return;
    lastPayload = payload;
    const state = payload ? JSON.parse(payload) : null;
    const scope = state ? state.branch + ":" + state.seat : "";
    const playbackChanged = state?.playback_revision !== liveState?.playback_revision;
    liveState = state;
    const scopeChanged = scope !== currentScope;
    if (scopeChanged) {
        currentScope = scope;
        byId("selected-round").value = "";
        rounds.clear();
        historyUnavailable = false;
    }
    if (scopeChanged || playbackChanged || !state || state.frame.second < currentSecond) {
        receipts.clear();
        shots.clear();
        document.querySelectorAll("details").forEach(detail => { detail.open = false; });
        window.scrollTo(0, 0);
    }
    refreshPlaybackControls(state);
    if (!state) {
        clearInterval(calculationTimer);
        calculationTimer = null;
        for (const id of ["raw", "archive", "reports", "command", "explanation", "roles", "history", "supply", "combat"])
            byId(id).replaceChildren();
        currentSecond = -1;
        byId("round-picker").hidden = true;
        byId("round-history-status").hidden = true;
        byId("selected-round").replaceChildren(new Option("当前轮次（跟随播放）", ""));
        return;
    }
    const {frame, seat} = state;
    currentSecond = frame.second;
    const raw = seat === "host" ? "" : frame.dispatch_json;
    const record = raw ? JSON.parse(raw) : null;
    const signedRound = record ? Math.floor(record.second / 60) + 1 : null;
    const viewedRound = roundOf(frame.second);
    if (signedRound) rounds.set(signedRound, {record, raw});
    const result = frame.result?.reason ? frame.result : null;
    text("phase", state.status);
    text("clock", "第 " + viewedRound + " / 60 轮 · 已播放 " + frame.second + " / 3600 秒");
    text("verdict", !result ? "" : {red: "红方获胜", blue: "蓝方获胜"}[result.winner] ||
        (result.reason === "technical_abort" ? "技术中止" : "平局"));
    text("seat", teams[seat]);
    text("objective", seat === "host" ? "切换红蓝席位可查看对应阵营的调度记录。" :
        teams[seat] + "指挥依据本方观测与各组上报签发任务，裁判按五点规则结算。");
    const names = new Map((state.units ?? []).map(unit => [unit.unit_id, unit.name]));
    const name = identity => names.get(identity) || identity;
    const requests = record?.supply_requests ?? {};
    refreshRoundPicker();
    renderDispatch();
    for (const delivery of frame.field_deliveries ?? []) {
        const key = [frame.second, delivery.source_id, delivery.target_id, delivery.category].join(":");
        receipts.set(key, "第 " + frame.second + " 仿真秒 · " + name(delivery.source_id) + " → " +
            name(delivery.target_id) + " · " + (resources[delivery.category] || delivery.category) + " " + amount(delivery.amount));
    }
    const requested = Object.entries(requests).flatMap(([role, items]) => items.map(item =>
        roles[role] + " · " + name(item.unit_id) + " 请求" + (resources[item.category] || item.category)));
    lines("supply", [...requested, ...[...receipts.values()].slice(-12).reverse()], "暂无保障请求或交付回执");
    for (const shot of state.attacks ?? []) shots.set(shot.event_id, shot);
    byId("combatPanel").hidden = false;
    lines("combat", [...shots.values()].slice(-12).reverse().map(shot => "第 " + shot.at + " 仿真秒 · " +
        name(shot.source?.unit_id) + " 命中 " + name(shot.target?.unit_id) + "，伤害 " + amount(shot.amount)), "等待首次交战回执");
    const button = byId("again");
    button.hidden = !state.action;
    button.disabled = !state.action_ready;
    button.textContent = labels[state.action] || "";
    button.onclick = () => window.frameElement?.qiongtuAction?.(state.action);
};

/** 将服务器仿真秒映射到已冻结的六十秒轮次。 */
function roundOf(second) {
    return Math.min(60, Math.floor(second / 60) + 1);
}

/** 以权威轮次范围生成播放选项，查看调度记录的下拉框保持独立。 */
function refreshPlaybackControls(state) {
    const picker = byId("playback-round");
    const speed = byId("playback-speed");
    byId("playback-round-picker").hidden = !state;
    byId("playback-speed-picker").hidden = !state;
    byId("playback-status").hidden = !state?.playback_seeking;
    const available = state?.first_playable_round > 0 && state.first_playable_round <= state.last_playable_round;
    const range = available ? state.first_playable_round + ":" + state.last_playable_round : "";
    if (picker.dataset.range !== range) {
        const choices = [new Option(available ? "选择轮次" : "暂无已完成轮次", "")];
        if (available)
            for (let round = state.first_playable_round; round <= state.last_playable_round; round++)
                choices.push(new Option("第 " + round + " 轮", String(round)));
        picker.replaceChildren(...choices);
        picker.dataset.range = range;
    }
    if (!state?.playback_seeking) picker.value = "";
    picker.disabled = !available || !state?.playback_ready || state.playback_seeking;
    speed.value = String(state?.playback_speed ?? 1);
}

/** 按后端记录显示墙钟耗时，只在作业仍在进行时更新秒数。 */
function renderCalculation() {
    clearInterval(calculationTimer);
    calculationTimer = null;
    const selected = Number(byId("selected-round").value);
    const playedRound = roundOf(liveState.frame.second);
    const calculations = liveState.calculations ?? [];
    const latest = calculations.at(-1);
    const round = selected || (latest?.round > playedRound && latest.status !== "completed" ? latest.round : playedRound);
    const record = calculations.find(item => item.round === round);
    let label = calculationLabels[record?.status];
    if (record?.status === "simulating") {
        const end = record.step_end_second;
        const stepSeconds = record.step_seconds === 10 ? 10 : 5;
        if (record.calculation_stage === "map") label = "正在读取本轮地图";
        else if (record.calculation_stage === "step" && Number.isInteger(end) && end % stepSeconds === 0 &&
            end > (round - 1) * 60 && end <= round * 60)
            label = "正在结算仿真第 " + (end - stepSeconds) + "–" + end + " 秒";
        else if (record.calculation_stage === "verify") label = "正在校验轮末地图";
        else if (record.calculation_stage === "save") label = "正在保存本轮结果";
        else label = "正在处理本轮规则（仿真第 " + ((round - 1) * 60) + "–" + (round * 60) + " 秒）";
    }
    if (!label) {
        if (rounds.has(round)) label = "缺少耗时记录";
        else if (round === roundOf(liveState.frame.second) && liveState.frame.phase === "technical_pause")
            label = calculationLabels.planning_failed;
        else label = "等待计算";
    }
    text("calculation-status", "第 " + round + " 轮 · " + label);
    const update = () => {
        const extra = record?.active_since > 0 ? Math.max(0, Date.now() / 1000 - record.active_since) : 0;
        const duration = record ? (record.elapsed_seconds + extra).toFixed(record.active_since ? 0 : 1) + " 秒" : "—";
        text("calculation-time", "计算耗时 " + duration);
    };
    update();
    if (record?.active_since > 0) calculationTimer = setInterval(update, 1000);
}

/** 更新已签发轮次列表，保留用户手动选择。 */
function refreshRoundPicker() {
    const picker = byId("selected-round");
    byId("round-picker").hidden = !liveState || liveState.seat === "host";
    const sorted = [...rounds.keys()].sort((left, right) => right - left);
    const currentLabel = "当前轮次 · 第 " + roundOf(liveState.frame.second) + " 轮";
    picker.options[0].text = currentLabel;
    if (sorted.join(",") !== [...picker.options].slice(1).map(option => option.value).join(",")) {
        const selected = picker.value;
        picker.replaceChildren(new Option(currentLabel, ""), ...sorted.map(round => new Option("第 " + round + " 轮", String(round))));
        if (rounds.has(Number(selected))) picker.value = selected;
    }
    const hint = byId("round-history-status");
    hint.hidden = !historyUnavailable;
    hint.textContent = historyUnavailable ? "暂时无法读取完整轮次历史，已显示收到的记录。" : "";
    lines("history", sorted.map(round => "第 " + round + " 轮 · 裁判采用 " +
        (rounds.get(round).record.accepted?.length ?? 0) + " 项任务"), "暂无已签发的本方轮次回执");
    if (byId("archive").closest("details").open) renderArchive();
}

/** 同步显示所选轮次的兵种上报、指挥签发与各组记录。 */
function renderDispatch() {
    const state = liveState;
    if (!state) return;
    renderCalculation();
    const {seat, frame} = state;
    const viewedRound = Number(byId("selected-round").value) || roundOf(frame.second);
    const entry = rounds.get(viewedRound);
    const record = entry?.record;
    const signedRound = record ? viewedRound : null;
    const historicalUnits = record?.observation?.units;
    const units = new Map((historicalUnits ?? state.units ?? []).map(unit => [unit.unit_id, unit]));
    const currentNames = new Map((state.units ?? []).map(unit => [unit.unit_id, unit.name]));
    const name = identity => units.get(identity)?.name || currentNames.get(identity) || identity;
    const brief = task => describeTask(task, name, record?.observation?.points ?? []);
    const waiting = seat === "host" ? "请切换红方或蓝方席位查看" : "等待本方兵种上报";
    const contacts = record?.observation?.contacts ?? [];
    const observation = "签发时本方共同可见 " + contacts.length + " 个对方单位" +
        (contacts.length ? "（" + contacts.map(contact => contact.unit_id).filter(Boolean).join("、") + "）" : "") + "。";
    const orderList = record?.commander ?? [];
    lines("reports", record ? Object.entries(roles).map(([key, label]) => {
        const suggested = (record.reports?.[key] ?? []).map(brief);
        return label + "上报：" + (suggested.length ? suggested.join(" ｜ ") : "未提交建议任务");
    }) : [], waiting);
    text("round", signedRound ? "第 " + signedRound + " 轮已签发" : "第 " + viewedRound + " 轮");
    text("command", record ? orderList.map(brief).join(" ｜ ") || "本轮未签发任务" :
        seat === "host" ? waiting : "等待双方本轮共同签发");
    const accepted = record?.accepted ?? [];
    const rejected = record?.rejected ?? [];
    byId("explanation").replaceChildren(...(record ? [
        "第 " + record.second + " 仿真秒完成签发。" + observation,
        "总指挥提交 " + orderList.length + " 项任务。裁判采用 " + accepted.length + " 项，拒绝 " +
            rejected.length + " 项。",
        ...(record.proposal_refs ?? []).map(ref => "指挥原样签发" + roles[ref.from_group] + "的建议 " + ref.task_id),
        ...(record.request_responses ?? []).map(reply => name(reply.unit_id) + " 请求" + resources[reply.category] + " · " +
            ({proposed: "保障组建议任务 " + reply.task_id, deferred: "保障组暂缓处理", unavailable: "保障组本轮无法处理"}[reply.status])),
        ...accepted.map(task => "采用 " + brief(task)),
        ...rejected.map(item => {
            const label = item.task_id ?? "第 " + (item.task_index + 1) + " 项任务";
            const reasons = [];
            if (item.conflict_detail) reasons.push(item.conflict_detail);
            if (item.blocked_by?.length) reasons.push("未通过的前置任务：" + item.blocked_by.join("、"));
            return "拒绝 " + label + "（" + item.code + "）" + reasons.join("。");
        })
    ] : [seat === "host" ? waiting : "本轮签发后显示指挥解读。"]).map(line => node("p", "", line)));
    text("raw", entry?.raw || "等待本方调度记录");
    byId("roles").replaceChildren(...Object.entries(roles).map(([key, label]) => {
        const card = node("article", "role");
        const heading = node("div", "head");
        const group = [...units.values()].filter(unit => unit.unit_type === key);
        heading.append(node("h3", "", label), node("small", "", seat === "host" ? "" : "本方单位 " + group.length));
        const modules = node("div", "role-modules");
        const assigned = orderList.filter(task => units.get(task.unit_id)?.unit_type === key);
        const suffix = signedRound ? " · 第 " + signedRound + " 轮" : "";
        const facts = record?.group_feedback?.[key];
        const details = [observation];
        if (group.length) details.push("本组单位 " + group.map(unit => name(unit.unit_id)).join("、"));
        for (const sample of facts?.observations ?? [])
            details.push(name(sample.unit_id) + (sample.observing ? " 本次观测到 " + sample.contact_count + " 个单位" : " 本次未执行观测"));
        for (const receipt of facts?.receipts ?? []) {
            const status = {completed: "已完成", failed: "失败", running: "执行中", pending: "等待执行",
                waiting: "等待前置任务", queued: "已排队", cancelled: "已取消"}[receipt.status] || receipt.status;
            const reason = {deadline_reached: "已到截止时间", rule_condition_met: "满足完成条件",
                dependency_failed: "前置任务失败", unit_retired: "单位已退场", target_retired: "目标已退场"}[receipt.reason] || receipt.reason;
            const progress = [status, reason];
            if (typeof receipt.position_changed_since_dispatch === "boolean")
                progress.push(receipt.position_changed_since_dispatch ? "位置较上次签发已变化" : "位置与上次签发相同");
            if (typeof receipt.at_destination === "boolean")
                progress.push(receipt.at_destination ? "当前已在目的地" : "当前未在目的地");
            details.push("签发前回执 " + receipt.task_id + " · " + progress.filter(Boolean).join("，"));
        }
        const values = [
            ["本组看到的信息", record ? details.join("\n") : waiting],
            ["本组收到的调度指令", record ? assigned.map(brief).join("\n") || "本轮未收到调度指令" : waiting]
        ];
        for (const [label, value] of values) {
            const section = node("section", "role-module");
            section.append(node("h4", "", label + suffix), node("p", "", value));
            modules.append(section);
        }
        card.append(heading, node("p", "note", duties[key]), modules);
        return card;
    }));
}

/** 合并服务器已确认历史，仅接收当前分支与席位记录。 */
window.renderQiongtuDispatchHistory = function (response) {
    if (!liveState || response.branch_id !== liveState.branch || response.side !== liveState.seat) return;
    historyUnavailable = response.unavailable === true;
    for (const record of response.records ?? []) {
        const round = roundOf(record.second);
        if (!rounds.has(round)) rounds.set(round, {record, raw: JSON.stringify(record, null, 2)});
    }
    refreshRoundPicker();
    renderDispatch();
};

byId("selected-round").addEventListener("change", renderDispatch);
byId("playback-round").addEventListener("change", event => {
    const round = Number(event.currentTarget.value);
    if (!liveState?.playback_ready || liveState.playback_seeking || !Number.isInteger(round)
        || round < liveState.first_playable_round || round > liveState.last_playable_round) return;
    byId("selected-round").value = "";
    renderDispatch();
    window.frameElement?.qiongtuAction?.("play-round:" + round);
});
byId("playback-speed").addEventListener("change", event => {
    const speed = event.currentTarget.value;
    if (liveState && ["0.5", "1", "2", "4"].includes(speed))
        window.frameElement?.qiongtuAction?.("play-speed:" + speed);
});

/** 展开后才整理本次播放已接收的本方轮次记录。 */
function renderArchive() {
    text("archive", JSON.stringify([...rounds.keys()].sort((left, right) => left - right).map(round => rounds.get(round).record), null, 2));
}

byId("archive").closest("details").addEventListener("toggle", event => {
    if (event.currentTarget.open) renderArchive();
    else text("archive", "");
});
if (window.frameElement?.qiongtuState) window.renderQiongtuBoard(window.frameElement.qiongtuState);
if (window.frameElement?.qiongtuHistoryRead?.result) window.renderQiongtuDispatchHistory(window.frameElement.qiongtuHistoryRead.result);
