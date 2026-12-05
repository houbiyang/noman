'use strict';

// 隔离验证规则阶段、席位权限和隐私，不连接真实对局或模型。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.resolve(__dirname, '../agent-workbench.html'), 'utf8');
class Element {
    constructor() {
        this.value = ''; this.disabled = false; this.hidden = false; this.textContent = '';
        this.details = []; this.classList = {toggle() {}};
    }
    set value(value) { this.inputValue = String(value); }
    get value() { return this.inputValue; }
    set innerHTML(value) {
        this.html = value;
        this.details = [...value.matchAll(/<details data-detail-key="([^"]+)"/g)]
            .map(match => ({dataset:{detailKey:match[1]}, open:false}));
    }
    get innerHTML() { return this.html || ''; }
    querySelectorAll(selector) {
        if (selector === 'details[data-detail-key][open]') return this.details.filter(detail => detail.open);
        if (selector === 'details[data-detail-key]') return this.details;
        return [];
    }
    addEventListener() {}
    checkValidity() { return true; }
    showModal() { this.open = true; }
    scrollIntoView() { this.scrolledIntoView = true; }
    focus() { this.focused = true; }
}
const nodes = new Map();
const node = identity => {
    if (!nodes.has(identity)) nodes.set(identity, new Element());
    return nodes.get(identity);
};
let interval;
const context = vm.createContext({document:{getElementById:node, querySelectorAll:() => []},
    structuredClone, setInterval(callback, milliseconds) { interval = {callback, milliseconds}; },
    crypto:{randomUUID:() => 'fixture-command'}, console});
vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
const run = source => vm.runInContext(source, context);
context.originalConnect = run('connect');
context.originalRequest = run('request');
const fixture = {
    role:'red', context:{branch_id:'fixture-branch', snapshot_id:'fixture-boundary'}, spatial_test:true,
    ruleset:{rule_version:'qinglan-fivepoint-custom-v1.1', terrain_version:'qinglan-terrain-v1.0', phase:'preparing'},
    clock:{phase:'preparing', ready:{red:false, blue:false}},
    capabilities:{can_set_ready:true, can_submit_fivepoint_plan:true},
};
const core = {
    rule_version:'qinglan-fivepoint-custom-v1.1', control_mode:'manual', phase:'planning', step:12, second:60,
    planning_active:false, planning_completed:true, waiting_sides:['red','blue'], public_control:{red:'7/3', blue:'7/6'},
    own_score:{control:'7/3', destruction:'2', resource:'25', total:'88/3'},
    own_resources:{energy:'3400/3', ammo:'300', material:'160'},
    planning_candidate:[{task_id:'核验<script>任务', unit_id:'R-G01', order:{action:'capture'}, target_point_id:'C', duration_steps:6}],
    own_tasks:[], points:Array.from({length:5}, (_, index) => ({point_id:String(index), owner:null})),
};
context.fixture = fixture; context.core = core;
let checks = 0;
function check(condition, description) { assert.ok(condition, description); checks++; }
async function main() {
    check(interval.milliseconds === 3000, '每三秒只读刷新');
    const manualView = {...fixture, fivepoint:{...core, persistent_tasks:true, phase:'paused'}};
    context.manualView = manualView;
    run('renderPlanning(manualView)');
    check(node('planningTitle').textContent === '单单位持续任务' && !node('unitTaskLink').hidden, '人工席位可进入沙盘下达单单位任务');
    check(node('decisionActions').hidden && node('plan').hidden && node('candidatePanel').hidden && node('planningRules').hidden,
        '持续任务不显示共同规划或双方确认');
    run("renderPlanning({...manualView,role:'host'})");
    check(node('unitTaskLink').hidden && node('plan').hidden, '主持人不代替玩家下达任务');
    run('renderPlanning(null)');
    check(node('refresh').disabled && node('plan').disabled && node('adoptCandidate').disabled, '未连接锁定');
    check(!/data-command=|togglePlayback|\/agents\/runs|review_agent_plan|enable_coordination/.test(html), '移除旧规则写入和跳步入口');
    check(!/三个共享控制点|共享控制区 A \/ B \/ C|红方胜利分/.test(html), '移除三点和总分误标');
    check(/当前语料为青岚五点总册 v1\.1/.test(html) && !/<summary>旧语料检索诊断<\/summary>/.test(html), '检索使用当前五点总册');
    check(/API 密钥/.test(html) && /直接输入密钥/.test(html) && !/密钥环境变量名/.test(html), '直接填写 API 密钥入口');
    check(/计分上限 · 120 分/.test(html) && /先比未舍入总分，再比有效控点量/.test(html), '计分上限与胜负条件清晰显示');
    check(node('ruleCardSettlement').textContent === '待连接', '未连接时不冒用本局结算间隔');
    run("renderRuleCard({...fixture, ruleset:{...fixture.ruleset,step_seconds:10,duration_seconds:3600,point_count:5}})");
    check(node('ruleCardSettlement').textContent === '每 10 仿真秒（待冻结）', '准备阶段展示待冻结的结算参数');
    run("renderRuleCard({...fixture,fivepoint:{...core,control_mode:'auto',step:24,settlement_seconds:10,settlement_origin_step:36}})");
    check(node('ruleCardSettlement').textContent === '每 5 仿真秒' && !node('ruleCardPlanningRow').hidden
        && node('ruleCardClockNote').textContent.includes('180 仿真秒'), '旧局切换边界之前仍按五秒展示');
    run("renderRuleCard({...fixture,fivepoint:{...core,control_mode:'auto',step:36,settlement_seconds:10,settlement_origin_step:36}})");
    check(node('ruleCardSettlement').textContent === '每 10 仿真秒' && !node('ruleCardClockNote').hidden, '切换边界起按十秒展示');
    run("renderRuleCard({...manualView,fivepoint:{...manualView.fivepoint,settlement_seconds:10,settlement_origin_step:0}})");
    check(node('ruleCardMode').textContent === '人工持续任务' && node('ruleCardPlanningRow').hidden
        && node('ruleCardBudgetRow').hidden && node('ruleCardClockNote').hidden, '人工模式只显示适用的节奏');
    check((node('roles').innerHTML.match(/agent-status-card/g) || []).length === 4, '红方未连接时保留本方四个角色位置');
    check(node('roles').innerHTML.includes('配置红方 AI 服务') && !node('roles').innerHTML.includes('配置蓝方 AI 服务'), '红方只显示本方模型填写入口');
    run("element('role').value='host'; renderAgentStatuses(null)");
    check((node('roles').innerHTML.match(/agent-status-card/g) || []).length === 8 && node('roles').innerHTML.includes('配置蓝方 AI 服务'), '主持人查看双方角色与配置入口');
    run("element('role').value='red'; renderAgentStatuses(null)");
    run('view=structuredClone(fixture); renderPlanning(view); renderPreparation(view)');
    check(!node('ready').hidden && !node('ready').disabled && node('plan').hidden, '操作员准备权限');
    run('view.clock.ready.red=true; renderPlanning(view)');
    check(node('ready').disabled, '防止重复准备');
    run("view.role='host'; renderPlanning(view)");
    check(node('enableRules').disabled, '单方就绪不能冻结');
    run('view.clock.ready.blue=true; renderPlanning(view)');
    check(!node('enableRules').disabled && !node('controlModeField').hidden, '双方就绪后冻结模式');
    for (const field of ['coordination','manual_battle','unit_interactions']) {
        context.conflictingField = field;
        run('view=structuredClone(fixture); view[conflictingField]={}; renderPlanning(view); renderPreparation(view)');
        check(node('ready').disabled && node('enableRules').disabled && node('plan').disabled, field + '规则隔离');
    }
    run('view=structuredClone(fixture); view.spatial_test=false; renderPlanning(view)');
    check(node('ready').disabled, '非空间局不可准备');
    await assert.rejects(run('plan()'), /未冻结五点/); checks++;
    run("view=structuredClone(fixture); view.fivepoint=structuredClone(core); session={role:'red'}; renderPlanning(view); renderFivepoint(view)");
    check(node('redScore').textContent === '2.33' && node('blueScore').textContent === '1.17', '有理数控点分');
    check(node('ownScores').innerHTML.includes('29.33') && !node('scorePanel').hidden, '本方总分');
    check(node('ownResources').textContent.includes('1,133.33'), '本方资源账户');
    check((node('points').innerHTML.match(/<tr>/g) || []).length === 5, '五个控制点');
    check(node('runs').innerHTML.includes('&lt;script&gt;') && !node('runs').innerHTML.includes('<script>'), '候选转义');
    check(node('runs').innerHTML.includes('30秒') && node('runs').innerHTML.includes('完整动作参数'), '候选参数可审阅');
    check(!node('adoptCandidate').disabled && !node('rejectCandidate').disabled, '本方人工处理');
    node('runs').details[0].open = true;
    run('renderFivepoint(view)');
    check(node('runs').details[0].open, '刷新保留展开详情');
    run("view.fivepoint.waiting_sides=['blue']; renderPlanning(view)");
    check(node('adoptCandidate').disabled && node('rejectCandidate').disabled, '防止本方二次处理');
    run("view.fivepoint.control_mode='auto'; renderPlanning(view)");
    check(node('decisionActions').hidden, '自动模式无人工按钮');
    await assert.rejects(run("reviewCandidate('adopt')"), /自动模式/); checks++;
    run("view.fivepoint=structuredClone(core); view.role='host'; renderPlanning(view); renderFivepoint(view)");
    check(node('scorePanel').hidden && !node('ownScores').innerHTML && !node('ownResources').textContent, '主持人隐藏私有账户');
    check(!node('runs').innerHTML.includes('R-G01') && !node('limitations').textContent.includes('own_score'), '主持人无私有候选');
    check(node('decisionActions').hidden && node('executionTasks').hidden, '主持人不代确认');
    run('view.fivepoint.planning_completed=false; renderPlanning(view)');
    check(!node('plan').disabled, '主持人共同启动');
    run('view.fivepoint.planning_active=true; renderPlanning(view)');
    check(node('plan').disabled, '禁止重复计算');
    run('view.fivepoint.planning_active=false; view.fivepoint.second=180; view.fivepoint.step=36; renderPlanning(view)');
    check(node('plan').disabled && node('planningSummary').textContent.includes('消费播放缓存'), '保留播放缓冲门禁');
    run("view.fivepoint.phase='technical_pause'; renderPlanning(view)");
    check(!node('retryPlanning').hidden && !node('retryPlanning').disabled, '主持人技术恢复');
    run("view.role='blue'; renderPlanning(view)");
    check(node('retryPlanning').disabled && node('hostPanel').hidden, '操作员不可技术恢复');
    run("view.fivepoint.phase='finished'; view.fivepoint.result={winner:'red',reason:'time_limit',scores:{red:core.own_score,blue:{total:'28'}}}; renderPlanning(view); renderFivepoint(view)");
    check(!node('finalPanel').hidden && node('finalScores').innerHTML.includes('蓝方'), '终局公开双方得分');
    check(node('result').textContent.includes('红方获胜') && node('result').textContent.includes('对局时限'), '中文终局裁决');
    check(node('adoptCandidate').disabled && node('decisionActions').hidden, '终局关闭采用');
    run("view.fivepoint.phase='aborted'; view.fivepoint.result={winner:null,reason:'technical_abort'}; renderFivepoint(view)");
    check(node('result').textContent.includes('不判胜负') && node('finalPanel').hidden, '技术中止不虚构胜负');
    run('session=null; view=null; configuration=null; clearSeatDisplay()');
    check(node('scorePanel').hidden && node('finalPanel').hidden && !node('ownScores').innerHTML, '切换清空成绩');
    check(node('adoptCandidate').disabled && node('plan').disabled && node('refresh').disabled, '切换锁定操作');
    check(!node('runs').innerHTML && !node('limitations').innerHTML && !node('tasks').innerHTML, '切换清空快照');
    let releaseOldProjection;
    context.delayedProjection = new Promise(resolve => { releaseOldProjection = resolve; });
    const oldRefresh = run("session={role:'red'}; request=()=>delayedProjection; refresh()");
    node('role').onchange();
    releaseOldProjection({...fixture, fivepoint:core});
    await oldRefresh;
    check(!node('runs').innerHTML && node('scorePanel').hidden, '旧席位的晚到快照不回填');
    let rejectOldProjection;
    context.delayedProjection = new Promise((resolve, reject) => { rejectOldProjection = reject; });
    const failedRefresh = run("session={role:'red'}; refresh()");
    node('role').onchange();
    rejectOldProjection(Error('旧席位私有请求错误'));
    await failedRefresh;
    check(node('connection').textContent.includes('尚未连接'), '旧席位晚到错误不污染新席位');

    let releaseDecision;
    context.commandResponse = new Promise(resolve => { releaseDecision = resolve; });
    context.acceptedView = {...structuredClone(fixture), fivepoint:{...structuredClone(core), waiting_sides:['blue']}};
    context.captureRequest = async route => {
        if (route === '/commands') return context.commandResponse;
        if (route === '/agents/configuration') return {configuration_frozen:true, configuration:{model:{}}};
        return structuredClone(context.acceptedView);
    };
    run("request=captureRequest; session={role:'red'}; view=structuredClone(fixture); view.fivepoint=structuredClone(core); renderPlanning(view)");
    const decision = run("reviewCandidate('adopt')");
    check(node('adoptCandidate').disabled && node('rejectCandidate').disabled, '提交期间立即锁定双方处理按钮');
    await assert.rejects(run("reviewCandidate('adopt')"), /原请求结果尚未核对/); checks++;
    releaseDecision({status:'succeeded'});
    await decision;
    check(node('adoptCandidate').disabled, '处理完成仍按等待席位锁定');
    run("view.fivepoint.agent_statuses={red:{commander:'queued',recon:'succeeded',ground:'running',support:'failed'},blue:{commander:'queued',recon:'running',ground:'succeeded',support:'interrupted'}}; view.fivepoint.agent_status_live=true; view.fivepoint.planning_active=true; renderAgentStatuses(view)");
    check((node('roles').innerHTML.match(/agent-status-card/g) || []).length === 4 && !node('roles').innerHTML.includes('蓝方智能体'), '红方只显示红方四个智能体');
    check(node('roles').innerHTML.includes('规划中') && node('roles').innerHTML.includes('规划失败'), '呈现本方运行和失败状态');
    run("view.fivepoint.agent_errors={red:{support:{code:'MODEL_OUTPUT_TRUNCATED',message:'模型输出被截断<script>'}},blue:{recon:{code:'MODEL_HTTP_ERROR',message:'蓝方私有诊断'}}}; renderAgentStatuses(view)");
    check(node('roles').innerHTML.includes('MODEL_OUTPUT_TRUNCATED') && node('roles').innerHTML.includes('&lt;script&gt;') && !node('roles').innerHTML.includes('蓝方私有诊断'), '显示本方具体失败原因并转义文本');
    check(!node('roles').innerHTML.includes('R-G01') && !node('roles').innerHTML.includes('核验'), '公共状态不包含私有候选');
    run("view.role='blue'; renderAgentStatuses(view)");
    check((node('roles').innerHTML.match(/agent-status-card/g) || []).length === 4 && !node('roles').innerHTML.includes('红方智能体'), '蓝方只显示蓝方四个智能体');
    check(node('roles').innerHTML.includes('规划中断'), '蓝方呈现自身中断状态');
    run("view.role='host'; renderAgentStatuses(view)");
    check((node('roles').innerHTML.match(/agent-status-card/g) || []).length === 8, '主持人显示双方八个智能体');
    run('view.fivepoint.agent_statuses={}; renderAgentStatuses(view)');
    check((node('roles').innerHTML.match(/未上报/g) || []).length === 8, '缺少上报时不伪造完成状态');
    let connections = 0;
    context.fakeConnect = async () => {
        connections++;
        run("session={role:element('role').value}; view=structuredClone(fixture); view.role=element('role').value; configuration={model:{}}; configurationFrozen=false; renderPlanning(view)");
    };
    run('session=null; view=null; configuration=null; connect=fakeConnect');
    await run("openAIConfiguration('blue')");
    check(connections === 1 && node('role').value === 'blue' && node('configPanel').open && !node('configPanel').hidden, '蓝方入口自动接入并展开填写表单');
    check(node('configPanel').scrolledIntoView && node('base_url').focused, '配置入口定位到接口填写处');
    await run("openAIConfiguration('blue')");
    check(connections === 1, '本方已接入时只展开配置，不重复连接');
    run('pending={kind:"command"}');
    await assert.rejects(run("openAIConfiguration('red')"), /先核对原请求/); checks++;
    run('pending=null');
    const settings = fs.readFileSync(path.resolve(__dirname, '../../unity-client/Assets/Sandbox/Scripts/Presentation/SandboxSettingsPanel.cs'), 'utf8');
    check(settings.includes('closeSettings') && settings.includes('saveSettings'), '原设置保存与关闭');
    check(!settings.includes('validateSettings') && !settings.includes('cancelSettings'), '原设置无重复操作');
    check(!/StartHealthCheck|CancelHealthCheck|连接检测|取消检测|testService/.test(settings), '原设置无连接检测');
    check(settings.includes('if (!ValidateSettings()) return;') && settings.includes('openAgentWorkbench'), '原设置校验和工作台入口');
    const requests = [];
    context.fakeFetch = async (url, options = {}) => {
        requests.push({url, body:options.body ? JSON.parse(options.body) : null});
        const body = url === '/api/local-session' ? {game_id:'fixture',access_token:'fixture-only'}
            : url.endsWith('/agents/configuration') ? {side:'red',configured:false,configuration_frozen:false,
                configuration:{model:{},commander:{},recon:{},ground:{},support:{}}}
            : structuredClone(fixture);
        return {ok:true, json:async () => body};
    };
    run("connect=originalConnect; request=originalRequest; fetch=fakeFetch; session=null; view=null; configuration=null; element('role').value='red'");
    await run('connect()');
    check(requests[0].body.capture_layout_sha256 === '__AGENT_CAPTURE_LAYOUT_SHA256__', '接入携带服务端要求的据点布局版本');
    check(requests.every(item => !item.url.includes('/models/test') && !item.url.includes('/planning')), '配置接入不自动发起付费模型请求');
    context.savedModelConfiguration = {side:'red',configured:true,credentials_ready:{model:true},configuration_frozen:false,
        configuration:{model:{enabled:true,base_url:'https://provider.invalid/v1',model:'saved-model',api_key:'',
            max_output_tokens:2048,timeout_seconds:45,temperature:null},embedding:{},rerank:{},
            commander:{},recon:{},ground:{},support:{}}};
    run('configuration=structuredClone(savedModelConfiguration.configuration); renderConfiguration(savedModelConfiguration)');
    check(node('base_url').value === 'https://provider.invalid/v1' && node('model').value === 'saved-model', '刷新配置恢复接口和模型');
    check(node('api_key').value === '' && node('api_key').placeholder.includes('已保存'), '已存密钥显示保存状态且不将掩码填入表单');
    run("prepareTest('model')");
    check(run('testDraft.configuration.api_key') === '', '刷新后连接测试提交空密钥以复用本方保存值');
    node('api_key').value = 'replacement-fixture-key';
    run("prepareTest('model')");
    check(run('testDraft.configuration.api_key') === 'replacement-fixture-key', '填写新密钥时提交新值');
    context.freezeView = {...structuredClone(fixture),role:'host',clock:{phase:'preparing',ready:{red:true,blue:true}}};
    context.freezeView.ruleset.map_ready = false;
    context.freezeView.ruleset.map_blockers = ['正式地图适配尚未完成'];
    let freezeRequests = 0;
    context.freezeRequest = async route => {
        if (route === '/view') return structuredClone(context.freezeView);
        if (route === '/fivepoint/map-release') {
            const error = Error('地图发布校验未通过');
            error.response = {release_ready:false, blockers:['P-05保障车驻留面未通过'],
                checks:[{passed:false,message:'P-05保障车驻留面未通过'}]};
            throw error;
        }
        if (route === '/commands') {
            freezeRequests++;
            const error = Error('五点规则地图尚未发布');
            error.httpStatus = 409;
            error.response = {error:{code:'FIVEPOINT_MAP_NOT_RELEASED'}};
            throw error;
        }
        throw Error('未声明的测试接口');
    };
    run("clearSeatDisplay(); session={role:'host'}; view=structuredClone(freezeView); request=freezeRequest; element('controlMode').value='manual'; renderPlanning(view)");
    check(!node('freezeStatus').hidden && node('freezeStatus').textContent.includes('地图适配'), '冻结按钮旁预先显示实际地图阻塞');
    await assert.rejects(run('freezeGame()'), /P-05保障车驻留面/); checks++;
    check(node('freezeStatus').textContent.includes('冻结失败') && node('freezeStatus').textContent.includes('FIVEPOINT_MAP_NOT_RELEASED'), '冻结拒绝在按钮旁持续显示错误码');
    await run('refresh()');
    check(node('freezeStatus').textContent.includes('冻结失败') && run('pending') === null && freezeRequests === 0, '地图发布未通过不提交冻结，自动刷新保留拒绝结果');
    check(!node('mapReleaseDetails').hidden && node('mapReleaseChecks').textContent.includes('P-05保障车驻留面'), '显示服务端实际地图验收失败项');
    run("element('role').value='red'; element('role').onchange()");
    check(node('freezeStatus').hidden && !node('freezeStatus').textContent, '切换席位清除上一席位冻结结果');
    check(node('mapReleaseDetails').hidden && !node('mapReleaseChecks').textContent, '切换席位清除发布结果');
    context.releaseCalls = [];
    context.successfulReleaseRequest = async (route, options) => {
        context.releaseCalls.push(route);
        if (route === '/view') return structuredClone(context.freezeView);
        if (route === '/fivepoint/map-release') {
            context.freezeView.ruleset.map_ready = true;
            return {release_ready:true, checks:[{passed:true,message:'测试地图发布通过'}]};
        }
        if (route === '/commands') {
            const payload = JSON.parse(options.body).payload;
            check(payload.control_mode === 'manual' && payload.persistent_tasks === true, '工作台只启用单单位持续任务人工局');
            return {status:'applied'};
        }
        throw Error('未声明的测试接口');
    };
    run("clearSeatDisplay(); session={role:'host'}; view=structuredClone(freezeView); request=successfulReleaseRequest; renderPlanning(view)");
    await run('freezeGame()');
    check(context.releaseCalls.indexOf('/fivepoint/map-release') < context.releaseCalls.indexOf('/commands'), '首次冻结先发布地图再提交冻结命令');
    check(node('freezeStatus').textContent.includes('已冻结') && !run('freezing') && !run('publishingMap'), '发布和冻结成功后解除按钮忙碌状态');
    run("clearSeatDisplay(); session={role:'red'}; view={...structuredClone(freezeView),role:'red'}");
    await assert.rejects(run('publishMap()'), /主持人/); checks++;
    context.credentialFixture = {...structuredClone(context.savedModelConfiguration), side:'blue', configuration_frozen:true,
        configured:false, credentials_ready:{model:false}};
    context.credentialRequest = async (route, options) => {
        check(route === '/agents/credentials', '补充密钥使用独立接口');
        const body = JSON.parse(options.body);
        check(Object.keys(body).sort().join(',') === 'api_key,kind' && body.kind === 'model', '补充凭据不提交冻结模型或策略参数');
        return {...structuredClone(context.credentialFixture), configured:true, credentials_ready:{model:true}};
    };
    run("clearSeatDisplay(); session={role:'blue'}; view={role:'blue',fivepoint:{phase:'planning',planning_active:false}}; configuration=structuredClone(credentialFixture.configuration); renderConfiguration(credentialFixture); request=credentialRequest; lockConfiguration(false)");
    check(!node('saveCredential').hidden && !node('saveCredential').disabled && !node('api_key').disabled, '冻结后空闲边界可填写和保存本方密钥');
    check(node('saveConfig').hidden && !node('credentialNotice').hidden, '冻结后隐藏完整配置保存入口并说明凭据补充范围');
    node('api_key').value = 'blue-private-fixture';
    await run('saveCredential()');
    check(node('api_key').value === '' && node('api_key').placeholder.includes('已保存'), '补充成功清除输入并使用脱敏保存标志');
    run("view.fivepoint.planning_active=true; lockConfiguration(false)");
    check(node('api_key').disabled && node('saveCredential').disabled, '共同规划进行中不允许替换密钥');
    run("clearSeatDisplay(); view={role:'host',fivepoint:{phase:'planning'}}; session={role:'host'}");
    await assert.rejects(run('saveCredential()'), /本方席位/); checks++;

    const savedSeats = new Map(), issuedRoles = [];
    let backendRun = 'fixture-run', offline = false, expiredToken = false;
    context.localStorage = {getItem:key=>savedSeats.get(key), setItem:(key,value)=>savedSeats.set(key,value),
        removeItem:key=>savedSeats.delete(key)};
    context.lifecycleFetch = async (url, options={}) => {
        if (offline) throw new TypeError('本机后端暂不可用');
        const response = (body, status=200) => ({ok:status===200, status, json:async()=>body,
            headers:{get:()=>backendRun}});
        if (url.endsWith('/connection-run')) return response({run_id:backendRun});
        if (url === '/api/local-session') {
            const {role} = JSON.parse(options.body);
            issuedRoles.push(role);
            return response({game_id:'fixture', role, access_token:'fixture-secret-'+role});
        }
        const role = options.headers.Authorization.split('-').at(-1);
        if (options.headers['X-Qiongtu-Run'] && options.headers['X-Qiongtu-Run'] !== backendRun)
            return response({error:{code:'CONNECTION_RUN_CHANGED'}},409);
        if (url.endsWith('/view') && expiredToken) {
            expiredToken = false;
            return response({error:{code:'SESSION_UNAUTHORIZED'}},401);
        }
        if (url.endsWith('/view')) return response({...structuredClone(fixture), role});
        if (url.endsWith('/agents/configuration')) return response({...structuredClone(context.savedModelConfiguration),side:role});
        throw Error('未声明的连接测试接口');
    };
    run('resetConnection(); fetch=lifecycleFetch; request=originalRequest');
    for (const role of ['red','blue','host']) {
        node('role').value = role;
        await node('role').onchange();
        check(run('session') === null, '首次切到'+role+'需要手动接入');
        await node('connect').onclick();
        check(run('session.role') === role && node('connect').disabled, role+'连上后保持已连接');
        run('resetConnection()');
        await run('syncConnection()');
        check(run('view.role') === role && node('connect').disabled, role+'刷新页面后自动恢复原席位');
    }
    check(savedSeats.size === 3 && [...savedSeats.values()].every(value=>!value.includes('fixture-secret')),
        '三席分别记住连接，浏览器储存不含令牌');
    node('role').value='blue';
    await node('role').onchange();
    check(run('view.role') === 'blue', '切回已连接席位时自动恢复');
    const countBeforeFailure = issuedRoles.length;
    offline = true;
    await assert.rejects(run('syncConnection()'), /暂不可用/); checks++;
    check(run('session.role') === 'blue' && node('connection').textContent.includes('自动恢复'), '短暂离线保留连接意图');
    offline = false;
    await run('syncConnection()');
    check(issuedRoles.length === countBeforeFailure && node('connection').textContent.includes('已连接'), '网络恢复复用原令牌');
    expiredToken = true;
    await run('syncConnection()');
    check(issuedRoles.length === countBeforeFailure+1 && issuedRoles.at(-1) === 'blue' && run('view.role') === 'blue',
        '令牌过期自动续接同一运行的同席位');
    backendRun = 'fixture-restarted';
    await assert.rejects(run('syncConnection()'), /程序已重启/); checks++;
    check(run('session') === null && !node('connect').disabled && node('connection').textContent.includes('重新连接'), '重启后要求手动连接');
    const countAfterRestart = issuedRoles.length;
    await run('syncConnection()');
    node('role').value='host';
    await node('role').onchange();
    check(issuedRoles.length === countAfterRestart && run('session') === null, '重启后的旧席位记录不自动申请令牌');
    console.log(`通过：${checks} 项工作台规则与隐私检查，未连接真实对局或模型。`);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
