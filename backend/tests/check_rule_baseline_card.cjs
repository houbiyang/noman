"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.resolve(__dirname, "../agent-workbench.html"), "utf8");
const renderSource = html.match(/^function renderRuleCard\(current\) \{[\s\S]*?^\}/m)?.[0];
assert.ok(renderSource, "规则卡片渲染函数存在");
assert.match(html, /function renderCooperation\(current\) \{\s*renderRuleCard\(current\);/);
assert.match(html, /计分上限 · 120 分/);

const fields = new Map();
function element(id) {
    if (!fields.has(id)) fields.set(id, {});
    return fields.get(id);
}
const render = vm.runInNewContext(renderSource + "\nrenderRuleCard", { element });
const ruleVersion = "qinglan-fivepoint-custom-v1.1";

render(null);
assert.equal(element("ruleBaselineCard").hidden, true);
render({ ruleset: { rule_version: ruleVersion, duration_seconds: 3600, step_seconds: 10, point_count: 5 } });
assert.equal(element("ruleCardSettlement").textContent, "每 10 仿真秒（待冻结）");
assert.equal(element("ruleCardDuration").textContent, "60 分钟");

const core = { rule_version: ruleVersion, control_mode: "auto", points: Array(5) };
render({ fivepoint: core, clock: { step_seconds: 5 } });
assert.equal(element("ruleCardSettlement").textContent, "每 5 仿真秒");
assert.equal(element("ruleBaselineCard").hidden, false);
assert.equal(element("ruleCardClockNote").hidden, true);

const upgraded = { ...core, settlement_seconds: 10, settlement_origin_step: 36 };
render({ fivepoint: { ...upgraded, step: 35 } });
assert.equal(element("ruleCardSettlement").textContent, "每 5 仿真秒");
assert.match(element("ruleCardClockNote").textContent, /180 仿真秒/);
render({ fivepoint: { ...upgraded, step: 36 } });
assert.equal(element("ruleCardSettlement").textContent, "每 10 仿真秒");
assert.equal(element("ruleCardBudgetRow").hidden, false);

render({ fivepoint: { ...upgraded, control_mode: "manual", persistent_tasks: true, settlement_origin_step: 0 } });
assert.equal(element("ruleCardMode").textContent, "人工持续任务");
assert.equal(element("ruleCardPlanningRow").hidden, true);
assert.equal(element("ruleCardBudgetRow").hidden, true);
assert.equal(element("ruleCardClockNote").hidden, true);

console.log("规则卡片的准备阶段、历史结算、节奏切换和人工模式检查通过。");
