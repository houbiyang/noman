"use strict";

// 隔离验证工作台的规则入口、共同边界与本方确认，不调用真实模型或用户对局。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const html = fs.readFileSync(path.resolve(__dirname, "../../backend/agent-workbench.html"), "utf8");
const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], {
    textContent: "", innerHTML: "", hidden: false, disabled: false, value: "",
    classList: { toggle() {} }, querySelectorAll() { return []; }, addEventListener() {},
}]));
// 模拟动态检索表单创建的节点，不连接浏览器或服务。
const getElement = identity => {
    if (!elements.has(identity)) elements.set(identity, { textContent:'', innerHTML:'', value:'', disabled:false,
        classList:{toggle() {}}, querySelectorAll() { return []; }, addEventListener() {} });
    return elements.get(identity);
};
const context = vm.createContext({ document: { getElementById: getElement, querySelectorAll: () => [] },
    structuredClone, setInterval() {}, console, crypto: { randomUUID: () => "fixture-request" } });
vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
const evaluate = code => vm.runInContext(code, context);
const fixture = {
    role: "red", context: { branch_id: "fixture-branch", snapshot_id: "displayed-boundary" },
    clock: { phase: "awaiting_confirmation", simulation_step: 12, ready: { red: true, blue: true } },
    capabilities: { can_submit_fivepoint_plan: true }, units: [], timeline: [],
    fivepoint: { rule_version: "qinglan-fivepoint-custom-v1.1", step: 12, second: 60, phase: "planning",
        control_mode: "manual", planning_active: false, planning_completed: true, waiting_sides: ["red", "blue"],
        planning_candidate: [{ task_id: "本方待命", unit_id: "R-G01", order: { action: "wait" }, duration_steps: 1 }],
        own_tasks: [], public_control: { red: "0", blue: "0" },
        points: Array.from({ length: 5 }, (_, index) => ({ point_id: "point-" + index, owner: null, progress: 0 })),
    },
};
context.fixture = fixture;

async function main() {
    assert.match(html, /id="retrievalForms"/);
    evaluate("view={role:'red',clock:{phase:'preparing'},coordination:{},capabilities:{can_set_ready:true}}; renderPlanning(view)");
    assert.equal(elements.get("plan").disabled, true);
    assert.equal(elements.get("ready").disabled, true);
    assert.match(elements.get("planningSummary").textContent, /旧三点|旧协同/);
    await assert.rejects(evaluate("reviewCandidate('adopt')"), /五点/);

    evaluate("view=structuredClone(fixture); renderPlanning(view); renderFivepoint(view)");
    assert.equal(elements.get("plan").disabled, true);
    assert.equal(elements.get("ready").hidden, true);
    assert.equal(elements.get("adoptCandidate").disabled, false);
    assert.match(html, /id="planningRules"[^>]*>[^<]*5[^<]*60[^<]*120/);
    assert.match(elements.get("boundaryStatus").textContent, /60/);
    assert.match(elements.get("runs").innerHTML, /本方待命/);
    assert.doesNotMatch(elements.get("runs").innerHTML, /B-G01/);
    assert.equal((elements.get("points").innerHTML.match(/<tr>/g) || []).length, 5);

    evaluate("view.fivepoint.waiting_sides=['blue']; renderPlanning(view)");
    assert.equal(elements.get("adoptCandidate").disabled, true);
    evaluate("view=structuredClone(fixture); view.fivepoint.control_mode='auto'; renderPlanning(view)");
    assert.equal(elements.get("decisionActions").hidden, true);
    await assert.rejects(evaluate("reviewCandidate('adopt')"), /自动模式/);

    const requests = [];
    context.captureRequest = async (route, options = {}) => {
        requests.push({ route, body: options.body ? JSON.parse(options.body) : null });
        if (route === "/view") return structuredClone(context.currentResponse);
        if (route === "/agents/configuration") return { side: "red", configured: true, configuration_frozen: true,
            configuration: { model: {model:context.frozenModelName || 'frozen-fixture'}, commander: {}, recon: {}, ground: {}, support: {} } };
        if (route === "/fivepoint/planning" && context.losePlanningResponse) {
            context.currentResponse.context.snapshot_id = "accepted-boundary";
            context.currentResponse.fivepoint.planning_active = true;
            throw Error("测试夹具：登记后响应丢失");
        }
        return { status: "planning", run_id: "fixture-round" };
    };
    context.currentResponse = structuredClone(fixture);
    context.currentResponse.role = "host";
    context.currentResponse.fivepoint.planning_completed = false;
    delete context.currentResponse.fivepoint.planning_candidate;
    evaluate("request=captureRequest; view=structuredClone(currentResponse); session={role:'host'}; renderPlanning(view)");
    assert.equal(elements.get("plan").disabled, false);
    await evaluate("plan()");
    const planningRequest = requests.find(item => item.route === "/fivepoint/planning");
    assert.ok(planningRequest);
    assert.equal(planningRequest.body.played_second, 0);
    assert.equal(planningRequest.body.context.snapshot_id, "displayed-boundary");
    assert.ok(requests.every(item => item.route !== "/agents/runs"));

    requests.length = 0;
    context.losePlanningResponse = true;
    await assert.rejects(evaluate("plan()"), /响应丢失/);
    await evaluate("checkPending()");
    assert.equal(requests.filter(item => item.route === "/fivepoint/planning").length, 1);
    assert.equal(evaluate("pending"), null);
    context.losePlanningResponse = false;

    requests.length = 0;
    context.currentResponse = structuredClone(fixture);
    evaluate("view=structuredClone(fixture); session={role:'red'}; renderPlanning(view)");
    await evaluate("reviewCandidate('adopt')");
    const decision = requests.find(item => item.route === "/commands");
    assert.equal(decision.body.command_type, "submit_fivepoint_plan");
    assert.equal(decision.body.payload.expected_step, 12);
    assert.equal(decision.body.payload.use_candidate, true);
    assert.equal(decision.body.context.snapshot_id, "displayed-boundary");
    assert.equal(requests[0].route, "/commands");
    await assert.rejects(evaluate("saveConfiguration()"), /冻结/);

    evaluate("view=structuredClone(fixture); view.role='host'; view.fivepoint.planning_active=true; renderPlanning(view)");
    assert.equal(elements.get("plan").disabled, true);
    evaluate("view.fivepoint.planning_active=false; view.fivepoint.planning_completed=true; renderPlanning(view)");
    assert.equal(elements.get("plan").disabled, true);
    evaluate("view.fivepoint.phase='technical_pause'; renderPlanning(view)");
    assert.equal(elements.get("retryPlanning").disabled, false);
    context.currentResponse = structuredClone(fixture);
    evaluate("configuration={model:{model:'saved-before-freeze'}}; configurationFrozen=false; frozenConfigurationLoaded=false; element('model').value='unsaved-draft'; session={role:'red'}");
    await evaluate('refresh()');
    assert.equal(elements.get('model').value, 'frozen-fixture');
    assert.equal(evaluate('frozenConfigurationLoaded'), true);
    assert.equal(evaluate('configurationFrozen'), true);
    context.currentResponse.context.branch_id = 'restored-branch';
    context.frozenModelName = 'restored-frozen-fixture';
    await evaluate('refresh()');
    assert.equal(elements.get('model').value, 'restored-frozen-fixture');
    assert.equal(evaluate('frozenConfigurationBranch'), 'restored-branch');
    evaluate("view=null; clearSeatDisplay()");
    assert.equal(elements.get("adoptCandidate").disabled, true);
    assert.equal(elements.get("plan").disabled, true);
    console.log("通过：旧三点隔离、五点展示、共同规划接口、同轮本方确认、自动模式、重复运行、冻结配置重读与席位清空。");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
