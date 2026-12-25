const $ = id => document.getElementById(id);
let csrf = '', items = [], kind = 'movie', following = '', currentView = 'search', metricsBusy = false, missingConfigCount = 0;
function syncConfigWarning() {
  $('config-warning').hidden = !missingConfigCount || currentView === 'settings';
}
function loadingNode(label) {
  const box = node('div', undefined, 'loading-state');
  box.setAttribute('role', 'status');
  const spin = node('span', undefined, 'spinner');
  spin.setAttribute('aria-hidden', 'true');
  box.append(spin, label);
  return box;
}
function formatDuration(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds || 0));
  const hours = Math.floor(seconds / 3600), mins = Math.floor((seconds % 3600) / 60), secs = seconds % 60;
  return hours > 0
    ? `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
    : `${mins}:${String(secs).padStart(2, '0')}`;
}
function confirmAction(title, message, confirmLabel = '确认') {
  return new Promise(resolve => {
    const dialog = $('confirm-dialog');
    $('confirm-title').textContent = title;
    $('confirm-message').textContent = message;
    $('accept-confirm').textContent = confirmLabel;
    let decided = false;
    const done = value => {
      if (decided) return;
      decided = true;
      $('confirm-form').onsubmit = null;
      $('cancel-confirm').onclick = null;
      dialog.onclose = null;
      if (dialog.open) dialog.close();
      resolve(value);
    };
    $('confirm-form').onsubmit = event => { event.preventDefault(); done(true); };
    $('cancel-confirm').onclick = () => done(false);
    dialog.onclose = () => done(false);
    dialog.showModal();
  });
}
let episodeTarget = null, episodeSeries = null, episodeItems = [], selectedEpisodes = new Set();
let episodeGeneration = 0, episodeTimer = null, episodeDeadline = 0, episodeVersionReady = false, episodeInitialSeason = false;
let selectedRelease = null, versionPreview = null, versionGeneration = 0, noticeTimer = null;
const versionLabels = {group:'发布组',resolution:'清晰度',codec:'编码',source:'片源类型',platform:'片源平台',audio:'音轨',subtitles:'字幕'};
const versionInputs = {group:'version-group',resolution:'quality',codec:'version-codec',source:'version-source',platform:'version-platform',audio:'version-audio',subtitles:'version-subtitles'};
function size(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return '大小未知';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${Number(bytes.toFixed(1))} ${units[unit]}`;
}
const playbackServer = document.documentElement.dataset.playbackUrl;
if (playbackServer) {
  document.querySelectorAll('a[href="/"]').forEach(link => { link.href = playbackServer + '/'; });
  document.querySelector('[data-view="playbacks"]').hidden = true;
  $('metadata-defaults').closest('.setting-block').hidden = true;
  document.querySelector('.delete-all-option').hidden = true;
  $('emby-download-policy').hidden = true;
  $('archive-mount-note').textContent = '新归档写入所选云盘。请在服务器 A 设置同一云盘目录的播放索引。';
}
if (['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)) {
  const ports = {'/': [8095, '/'], '/search/': [9696, '/search/'], '/sonarr/': [8989, '/sonarr/'], '/qb/': [8080, '/'], '/openlist/': [5244, '/openlist/']};
  document.querySelectorAll('a[href]').forEach(a => { const target = ports[a.getAttribute('href')]; if (target) a.href = `${location.protocol}//${location.hostname}:${target[0]}${target[1]}`; });
}
function node(tag, value, cls, symbol) {
  const el = document.createElement(tag);
  if (value !== undefined) el.textContent = value;
  if (cls) el.className = cls;
  if (symbol) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    svg.setAttribute('class', 'icon'); svg.setAttribute('aria-hidden', 'true');
    use.setAttribute('href', '#i-' + symbol); svg.append(use); el.prepend(svg);
  }
  return el;
}
function hideNotice() {
  clearTimeout(noticeTimer);
  noticeTimer = null;
  $('notice').hidden = true;
}
function notice(message, error = false, actionLabel = '', onAction = null) {
  if ($('episodes-dialog').open) { $('episode-notice').textContent = message; $('episode-notice').hidden = false; return; }
  if ($('follow-dialog').open) { $('follow-notice').textContent = message; $('follow-notice').hidden = false; return; }
  clearTimeout(noticeTimer);
  $('notice-text').textContent = message;
  const act = $('notice-action');
  act.hidden = !actionLabel || typeof onAction !== 'function';
  act.textContent = actionLabel || '';
  act.onclick = act.hidden ? null : () => { hideNotice(); onAction(); };
  $('notice').className = error ? 'error' : '';
  $('notice').hidden = false;
  if (!error) noticeTimer = setTimeout(hideNotice, 8000);
}
$('dismiss-notice').onclick = hideNotice;
async function api(path, body) {
  const requestSession = csrf;
  let response;
  try { response = await fetch('/discover/api/' + path, {method: body === undefined ? 'GET' : 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: body === undefined ? undefined : JSON.stringify(body)}); }
  catch { throw new Error('无法连接影院服务，请检查网络后重试。'); }
  if (response.status === 401 && csrf === requestSession) signedIn(false);
  let data;
  try { data = await response.json(); } catch { throw Object.assign(new Error(response.status === 401 ? '会话已失效，请使用 Emby 管理员账号登录。' : '服务暂时不可用，请稍后重试。'), {status: response.status}); }
  if (!response.ok) throw Object.assign(new Error(data.error || '操作失败，请稍后重试。'), {status: response.status});
  return data;
}
async function action(button, work) { if (button) button.disabled = true; try { await work(); } catch (error) { notice(error.message, true); } finally { if (button) button.disabled = false; } }
function signedIn(value, username = '') {
  const leavingAccount = !value && Boolean(csrf);
  hideNotice();
  $('login-error').hidden = true;
  $('login-error').textContent = '';
  if (value) {
    $('logout').title = username ? `退出登录（当前账号：${username}）` : '退出登录';
    loadRecommendations();
    setupUser = username || $('username').value;
    $('setup-username').value = setupUser;
    $('setup-current-user').textContent = setupUser;
  } else {
    setupState = null; setupSeen = false; setupUser = '';
    statusGeneration++; statusRequest = null;
    for (const id of ['setup-guide', 'setup-expand', 'health-issues', 'health-stale', 'native-issues']) $(id).hidden = true;
    clearSetupSecrets();
    $('setup-account').reset(); updateAccountMode();
    setupFeedback();
    recommendationGeneration++;
    missingConfigCount = 0;
    csrf = '';
    $('logout').title = '';
    $('cloud-form').reset();
    $('mount-form').reset();
    $('openlist-user').value = $('openlist-password').value = '';
    $('openlist-credentials').open = false;
    openlistCredentialsNeeded = null;
    setActiveMount('/aliyun');
    mountEntries = null;
    $('mount-choice').replaceChildren();
    $('mount-choices').hidden = $('mount-feedback').hidden = true;
    updateMountControls();
    $('retention-form').reset();
    delete $('days').dataset.edited;
    $('query').value = '';
    document.querySelector('[name=kind][value=movie]').checked = true;
    $('recommendation-groups').replaceChildren();
    resetSearch();
    ['series-list', 'task-list', 'playback-list'].forEach(id => $(id).replaceChildren());
    resetTaskView();
    $('series-refresh-status').textContent = $('task-refresh-status').textContent = $('playback-refresh-status').textContent = '';
    show('search');
    ['follow-dialog', 'episodes-dialog', 'task-dialog', 'confirm-dialog'].forEach(id => $(id).close());
  }
  $('login').hidden = value || leavingAccount;
  for (const id of ['workspace', 'metrics', 'logout', 'watch']) $(id).hidden = !value;
  document.querySelector('nav').hidden = !value;
  if (!value && !leavingAccount) {
    try {
      const name = sessionStorage.getItem('cinema-setup-login');
      if (name) {
        sessionStorage.removeItem('cinema-setup-login');
        $('username').value = name;
        $('login-hint').textContent = '统一账号已更新。请使用新凭据登录，然后继续设置。';
        $('login-hint').hidden = false;
      }
    } catch {}
  }
  if (value) $('login-hint').hidden = true;
  // A fresh document separates the next login from outstanding polls and dialog state.
  if (leavingAccount) location.reload();
}
let recommendationGeneration=0, recommendationOrigin=null;
if (typeof ResizeObserver !== 'undefined') {
  new ResizeObserver(()=>document.body.style.setProperty('--notice-space', $('notice').hidden?'0px':($('notice').offsetHeight+24)+'px')).observe($('notice'));
}
const narrowScreen=matchMedia('(max-width:760px)');
function orderRecommendations(){
  const host=$('recommendation-groups');
  const first=narrowScreen.matches?document.querySelector('[name=kind]:checked').value:'movie';
  const preferred=host.querySelector('[data-kind="'+first+'"]');
  if(preferred && preferred!==host.firstElementChild)host.prepend(preferred);
}
narrowScreen.addEventListener('change',orderRecommendations);
async function loadRecommendations(){
  const generation=++recommendationGeneration;
  $('recommendation-status').textContent='正在读取站点近期列表…';$('recommendation-groups').replaceChildren();
  try{
    const result=await api('recommendations');
    if(generation!==recommendationGeneration)return;
    const values=result.items||[];
    $('recommendation-status').textContent=result.message||'优先显示站点中文片名，点击直接搜索。近期列表按做种人数排序，每 30 分钟更新；非全站完整热榜。';
    for(const [type,label,symbol] of [['movie','热门电影','film'],['tv','热门剧集／综艺','tv']]){
      const list=values.filter(v=>v.kind===type);if(!list.length)continue;
      const section=node('section',undefined,'recommendation-column');section.dataset.kind=type;section.append(node('h3',label,undefined,symbol));
      const links=node('ol');
      list.forEach((v,index)=>{
        const item=node('li'),button=node('button',undefined,'recommendation-link');button.type='button';button.title=v.release;
        const body=node('span',undefined,'recommendation-body');body.append(node('strong',v.title),node('small',`${v.site} · 做种 ${v.seeders}`));
        button.append(node('span',String(index+1).padStart(2,'0'),'recommendation-rank'),body,node('span','搜索','recommendation-action','arrow'));
        button.onclick=()=>{recommendationOrigin={button,scroll:scrollY};document.querySelector(`[name=kind][value=${type}]`).checked=true;$('query').value=v.query;$('search-form').requestSubmit();};
        item.append(button);links.append(item);
      });section.append(links);$('recommendation-groups').append(section);
    }
    orderRecommendations();
    $('welcome').hidden=values.length>0||$('search').classList.contains('has-results');
  }catch(error){if(generation===recommendationGeneration)$('recommendation-status').textContent='站点近期列表暂时不可用；仍可直接搜索。';}
}
const metaTones = {'免费':'success','追更中':'success','已发布':'success','已发布到云盘':'success','清单暂不可用':'warning','播放中':'success','网盘直连跳转':'success','下载中':'info','下载已完成':'info','等待连接':'info','获取资源信息':'info','排队下载':'info','下载校验中':'info','归档中':'info','提交上传中':'info','上传中':'info','校验完成，等待发布':'info','发布确认中':'info','部分已发布':'info','同步集数中':'info','等待导入':'info','等待上传':'info','已暂停':'warning','下载已暂停':'warning','已取消':'warning','已取消，文件保留':'warning','取消处理中':'warning','删除处理中':'warning','操作待核对':'warning','等待归档复核':'warning','待选版本':'warning','未发现可归档视频':'warning','直连尚未确认':'warning','下载异常':'danger','下载出错':'danger','源文件缺失':'danger','归档失败':'danger','上传未完成':'danger','规则异常':'danger','VPS 中转':'danger','请求失败':'danger'};
function row(title, meta, cls = 'result-row') {
  const el = node('article', undefined, cls), body = node('div', undefined, 'row-body');
  body.append(node('h3', title, 'row-title', cls === 'series-row' ? 'tv' : cls === 'task-row' ? 'download' : cls === 'playback-row' ? 'play' : cls === 'upload-row' ? undefined : kind === 'tv' ? 'tv' : 'film'));
  const details = node('div', undefined, 'row-meta');
  meta.filter(v => v !== undefined && v !== null && v !== '').forEach(v => details.append(node('span', String(v), Object.hasOwn(metaTones,v) ? 'status-label ' + metaTones[v] : undefined)));
  body.append(details); el.append(body); return el;
}
async function show(view) { if (currentView === 'settings' && view !== 'settings') clearSetupSecrets(); currentView = view; syncConfigWarning(); document.querySelectorAll('.view').forEach(el => el.hidden = el.id !== view); document.querySelectorAll('[data-view]').forEach(el => { if (el.dataset.view === view) el.setAttribute('aria-current', 'page'); else el.removeAttribute('aria-current'); }); try { if (view === 'settings') await status(); if (view === 'series') await series(); if (view === 'tasks') await tasks(); if(view==='playbacks')await playbacks(); } catch (e) { notice(e.message, true); } }
document.querySelectorAll('[data-view]').forEach(el => el.onclick = () => show(el.dataset.view));
['username', 'password'].forEach(id => $(id).addEventListener('input', () => { $('login-error').hidden = true; }));
async function checkFirstRun() {
  if (playbackServer) return false;
  const info = await api('first-run');
  if (info.pending !== true) {
    firstRunToken = '';
    return false;
  }
  const regionNames = Intl.DisplayNames && new Intl.DisplayNames(['zh-CN'], {type:'region'});
  const selected = info.metadata_country || 'CN';
  const options = (info.countries || ['CN']).map(code =>
    new Option(regionNames ? regionNames.of(code) : code, code, code === selected, code === selected));
  options.sort((a, b) => a.text.localeCompare(b.text, 'zh-CN'));
  const country = $('first-run-country');
  country.replaceChildren(...options);
  country.disabled = Boolean(info.metadata_country);
  $('first-run-country-help').textContent = country.disabled
    ? '继续上次设置时，沿用已提交的影片资料地区。'
    : '电影和电视剧共用这个默认地区。资料语言默认为简体中文。';
  $('first-run-retry').hidden = $('login').hidden = true;
  $('first-run-code-field').hidden = $('first-run-code').disabled = Boolean(firstRunToken);
  $('first-run').hidden = false;
  (firstRunToken ? $('first-run-username') : $('first-run-code')).focus();
  return true;
}

function showFirstRunLogin(message, retry = false) {
  $('first-run').hidden = true;
  $('login').hidden = false;
  $('login-hint').textContent = message;
  $('login-hint').hidden = false;
  $('first-run-retry').hidden = !retry;
}

async function reopenFirstRun() {
  if (csrf) { firstRunToken = ''; return; }
  try {
    if (!await checkFirstRun()) showFirstRunLogin('首次设置已结束，请使用影院管理员账号登录。');
  } catch {
    showFirstRunLogin('暂时无法确认首次设置状态，请重试或使用已有账号登录。', true);
  }
}
window.addEventListener('cinema-setup-link', reopenFirstRun);
$('first-run-retry').onclick = () => action($('first-run-retry'), reopenFirstRun);

$('first-run-form').onsubmit = async event => {
  event.preventDefault();
  const button = $('first-run-submit');
  if (button.disabled) return;
  const feedback = $('first-run-status');
  const password = $('first-run-password').value;
  feedback.hidden = false;
  feedback.className = 'login-error';
  if (password !== $('first-run-confirm').value) {
    feedback.textContent = '两次输入的密码不同，请重新确认。';
    $('first-run-confirm').focus();
    return;
  }
  const name = $('first-run-username').value.trim();
  const token = firstRunToken || $('first-run-code').value.trim();
  button.disabled = true;
  feedback.className = 'muted';
  feedback.textContent = '正在创建管理员并验证各服务，请保持此页打开…';
  try {
    const result = await api('first-run', {token, username:name, password, metadata_country:$('first-run-country').value});
    firstRunToken = '';
    $('first-run-form').reset();
    $('first-run').hidden = true;
    await startPortalSession(result);
  } catch (error) {
    if (csrf) { notice(error.message, true); return; }
    if ([403,409].includes(error.status)) {
      firstRunToken = '';
      $('first-run-form').reset();
      feedback.hidden = true;
      $('username').value = name;
      showFirstRunLogin(error.status === 403
        ? '设置码无效。已有账号可直接登录；首次安装可重新打开安装器显示的设置链接。'
        : '首次设置已结束，请使用已创建的管理员账号登录。', error.status === 403);
    } else {
      feedback.className = 'login-error';
      feedback.textContent = error.status === 400
        ? error.message
        : '暂时无法确认创建结果。请稍后重试，或重新打开安装器的设置链接查看状态。';
    }
  } finally { button.disabled = false; }
};

async function startPortalSession(result) {
  csrf = result.csrf;
  firstRunToken = '';
  $('first-run').hidden = $('first-run-retry').hidden = true;
  signedIn(true, result.username);
  metrics();
  if (location.hash === '#settings') {
    history.replaceState(null, '', location.pathname);
    return show('settings');
  }
  await status();
}

$('login-form').onsubmit = async event => {
  event.preventDefault();
  const button = event.submitter || $('login-form').querySelector('button');
  button.disabled = true;
  $('login-error').hidden = true;
  try {
    const result = await api('login', {username: $('username').value, password: $('password').value});
    $('password').value = '';
    await startPortalSession(result);
  } catch (error) {
    if ($('login').hidden) notice(error.message, true);
    else { $('login-error').textContent = error.message; $('login-error').hidden = false; }
  } finally {
    button.disabled = false;
  }
};
$('logout').onclick = () => action($('logout'), async () => { await api('logout', {}); signedIn(false); });
let searchGeneration=0, searchWarnings=[], submittedQuery='', composing=false;
$('toggle-filters').onclick=()=>{
  const open=$('filters').classList.toggle('expanded');
  $('toggle-filters').setAttribute('aria-expanded',String(open));
};
$('back-recommendations').onclick=()=>{
  const origin=recommendationOrigin;
  $('query').value='';
  resetSearch();
  if(origin?.button.isConnected){
    origin.button.focus({preventScroll:true});
    scrollTo(0,origin.scroll);
  }else $('query').focus();
};
function resetFilters() {
  $('resolution').value = '';
  $('codec').value = '';
  $('site').value = '';
  $('free').checked = false;
  $('zero-last').checked=false; $('sort-order').value='size';
  render();
  if (narrowScreen.matches) {
    $('filters').classList.remove('expanded');
    $('toggle-filters').setAttribute('aria-expanded','false');
    $('toggle-filters').focus();
  } else $('resolution').focus();
}
$('reset-filters').onclick = resetFilters;
function resetSearch() {
  searchGeneration++;
  submittedQuery=''; recommendationOrigin=null;
  $('search-tools').hidden=true;
  $('search-form').querySelector('button').disabled=false;
  items = [];
  $('results').replaceChildren();
  $('result-count').textContent = '';
  for (const id of ['filters', 'search-warning', 'tv-download-note']) $(id).hidden = true;
  $('search').classList.remove('has-results');
  $('welcome').hidden = $('recommendation-groups').childElementCount > 0;
}
function invalidateResults(){
  if(!composing && $('query').value.trim()!==submittedQuery)resetSearch();
}
$('query').addEventListener('input',invalidateResults);
$('query').addEventListener('compositionstart',()=>{composing=true;$('results').inert=true;});
$('query').addEventListener('compositionend',()=>{composing=false;$('results').inert=false;invalidateResults();});
async function search(button = $('search-form').querySelector('button')) {
  const query = $('query').value.trim();
  if (!query) { resetSearch(); $('query').focus(); return; }
  const generation=++searchGeneration;
  button.disabled=true;
  try {
    submittedQuery=query; items=[];
    const origin=recommendationOrigin;
    $('search-tools').hidden=false;
    $('back-recommendations').hidden=!origin;
    $('toggle-filters').hidden=true;
    $('toggle-filters').setAttribute('aria-expanded','false');
    $('filters').classList.remove('expanded');
    $('tv-download-note').hidden=true;
    kind=document.querySelector('[name=kind]:checked').value;
    const requestedKind=kind;
    const spinner=node('span',undefined,'spinner inline-spinner');spinner.setAttribute('aria-hidden','true');
    $('result-count').replaceChildren(spinner,'正在搜索各站点，可能需要几十秒…'); $('results').replaceChildren();
    $('filters').hidden=true; $('search-warning').hidden=true; $('welcome').hidden=true; $('search').classList.add('has-results');
    if(origin) {
      $('result-count').focus({preventScroll:true});
      window.scrollTo(0,0);
    }
    const result=await api('search?'+new URLSearchParams({q:query,kind:requestedKind}));
    if(generation!==searchGeneration)return;
    items=result.items; searchWarnings=[...(result.warnings||[])];
    const fallback=kind==='movie'&&!items.some(i=>i.resolution==='1080p');
    if(fallback&&items.length)searchWarnings.push('没有找到 1080p 资源，已显示全部清晰度。');
    $('resolution').value=kind==='movie'&&!fallback?'1080p':'';
    $('codec').value=''; $('free').checked=false;
    $('site').replaceChildren(new Option('全部站点',''),...[...new Set(items.map(v=>v.site).filter(Boolean))].map(v=>new Option(v,v)));
    $('filters').hidden=$('toggle-filters').hidden=!items.length;
    render();
  } catch(e) {
    if(generation!==searchGeneration)return;
    $('result-count').textContent='搜索未完成，请检查站点连接后重试。';
    notice(e.message, true);
  } finally {
    if(generation===searchGeneration)button.disabled=false;
  }
}
$('search-form').onsubmit=event=>{event.preventDefault();search(event.submitter || undefined);};
document.querySelectorAll('[name=kind]').forEach(input=>input.onchange=()=>{
  orderRecommendations();
  if($('query').value.trim() && !composing)search();
});
function versionSummary(fields) { return Object.entries(fields || {}).filter(([,v])=>v).map(([k,v])=>`${versionLabels[k]}：${v}`).join(' · '); }
function currentVersionFields() {
  return Object.fromEntries(Object.entries(versionInputs).map(([key,id])=>[key,$(id).value.trim()]));
}
function followMode() { return document.querySelector('[name=follow-mode]:checked').value; }
function selectedCandidate() { return versionPreview?.candidates.find(c=>c.id===following); }
function replacingVersion() {
  const existing=selectedCandidate()?.version, current=currentVersionFields();
  return !!existing && Object.keys(current).some(k=>(existing[k]||'')!==current[k]);
}
function syncFollowMode() {
  const seasonOption=document.querySelector('[name=follow-mode][value=season]');
  seasonOption.disabled=!$('season').options.length;
  $('follow-season-row').hidden=seasonOption.disabled;
  $('follow-manual-row').hidden=!selectedRelease;
  if ((seasonOption.checked && seasonOption.disabled) || (followMode()==='manual' && !selectedRelease)) $('follow-all').checked=true;
  const mode=followMode(), replacing=replacingVersion();
  $('season-label').hidden=mode!=='season';
  $('version-summary').textContent=versionSummary(currentVersionFields()) || '请选择版本条件';
  $('scope-help').textContent={
    all:'搜索符合版本条件的旧集，并持续追更新集。',
    future:'只追更后续新集，不补齐旧集。',
    season:'仅搜索并追更所选季的匹配资源。',
    manual:'下一步选择具体集数，不会开启新的自动追更。'
  }[mode];
  $('existing-version').hidden=!replacing;
  if(replacing) $('existing-version').textContent='当前版本：'+versionSummary(selectedCandidate().version)+'。新版本：'+versionSummary(currentVersionFields())+'。已下载和正在下载的内容将保留。';
  const verb={all:'补齐并追更',future:'仅追更新集',season:'追更第 '+$('season').value+' 季',manual:'下一步，选择集数'}[mode];
  $('submit-version').textContent=(replacing?'更换版本并':'')+verb;
  $('submit-version').disabled=!following;
  $('group-help').hidden=!selectedRelease || !!$('version-group').value.trim();
  if($('group-help').hidden) $('version-group').removeAttribute('aria-describedby');
  else $('version-group').setAttribute('aria-describedby','group-help');
}
function fillVersion(fields, editable) {
  Object.entries(versionInputs).forEach(([key,id])=>{ $(id).value=fields?.[key] || ''; $(id).disabled=!editable; });
  $('version-extra').open=editable && !$('version-group').value;
}
Object.values(versionInputs).forEach(id=>$(id).addEventListener('input',syncFollowMode));
$('version-group').addEventListener('invalid',()=>{$('version-extra').open=true;});
document.querySelectorAll('[name=follow-mode]').forEach(input=>input.onchange=syncFollowMode);
$('season').onchange=syncFollowMode;
function chooseSeries() {
  following=$('series-match').value;
  const candidate=selectedCandidate();
  $('season').replaceChildren(...(candidate?.seasons || []).map(v=>new Option('第 '+v+' 季',v)));
  $('series-title').hidden=!candidate;
  if(candidate) $('series-title').textContent=candidate.title+(candidate.year?' · '+candidate.year:'');
  $('follow-options').hidden=!candidate;
  syncFollowMode();
}
$('series-match').onchange=chooseSeries;
$('correct-series').onclick=()=>{
  $('series-picker').hidden=false;$('series-correction').open=true;
  $('correct-series').hidden=true;$('series-match').value='';
  chooseSeries();$('series-query').focus();
};
async function previewSeries(query) {
  const generation=++versionGeneration;
  const request={release_id:selectedRelease.id};
  if(query){
    request.series_query=query;
    $('series-match').replaceChildren();
    $('series-match-label').hidden=$('series-match').hidden=true;
    chooseSeries();
  }
  $('version-loading').hidden=false;$('follow-notice').hidden=true;
  $('version-content').disabled=true;$('submit-version').disabled=true;
  try {
    const preview=await api('preview-version',request);
    if(generation!==versionGeneration || !$('follow-dialog').open)return;
    const candidates=preview.available ? preview.candidates : [];
    const automatic=typeof preview.selected_id==='string' && candidates.find(c=>c.id===preview.selected_id);
    if(preview.available){
      if(!versionPreview?.available) fillVersion(preview.fields,true);
      versionPreview=preview;
    } else versionPreview={...versionPreview,candidates:[]};
    $('series-match').replaceChildren(new Option('请选择剧集／综艺',''),...candidates.map(c=>new Option(c.title+(c.year?' · '+c.year:''),c.id)));
    $('series-match').value=automatic?.id || '';
    $('series-picker').hidden=!!automatic;
    $('correct-series').hidden=!automatic;
    $('series-match-label').hidden=$('series-match').hidden=!candidates.length;
    $('series-correction').open=!candidates.length;
    chooseSeries();
    if(!candidates.length) {
      $('follow-notice').textContent=(preview.message || '未找到剧集。')+' 也可返回列表，使用“下载此资源”。';
      $('follow-notice').hidden=false;
    }
    $('version-content').hidden=false;
  } catch(error) {
    if(generation===versionGeneration && $('follow-dialog').open) {
      $('follow-notice').textContent=error.message;$('follow-notice').hidden=false;
      $('version-content').hidden=false;
      if(!following){$('series-picker').hidden=false;$('series-correction').open=true;}
    }
  } finally {
    if(generation===versionGeneration && $('follow-dialog').open) {
      $('version-loading').hidden=true;$('version-content').disabled=false;
      $('submit-version').disabled=!following;
      const focus=following ? ($('group-help').hidden?'follow-all':'version-group') : ($('series-match').hidden?'series-query':'series-match');
      if(focus==='version-group') $(focus).focus();
      else {$(focus).focus({preventScroll:true});$('follow-dialog').scrollTop=0;}
    }
  }
}
function searchSeries() {
  const query=$('series-query').value.trim();
  if(query) return previewSeries(query);
  $('series-query').focus();
}
$('search-series').onclick=searchSeries;
$('series-query').onkeydown=event=>{if(event.key==='Enter' && !event.isComposing){event.preventDefault();searchSeries();}};
async function openResource(item) {
  selectedRelease=item;versionPreview=null;following='';
  $('follow-title').textContent='按此版本追更';$('version-resource').textContent=item.title;
  $('series-title').hidden=$('series-picker').hidden=$('follow-options').hidden=true;
  $('series-match').replaceChildren();$('series-match-label').hidden=$('series-match').hidden=true;
  $('series-query').value='';$('follow-all').checked=true;$('version-extra').open=false;
  $('version-content').hidden=true;$('submit-version').disabled=true;
  $('follow-dialog').showModal();
  await previewSeries();
}
function openFollow(item) {
  versionGeneration++;selectedRelease=null;versionPreview=null;following=String(item.tvdbId);
  $('follow-title').textContent='设置追更范围';$('series-title').textContent=item.title;
  $('series-title').hidden=false;$('version-resource').textContent='';
  $('version-loading').hidden=$('series-picker').hidden=$('follow-notice').hidden=true;
  $('correct-series').hidden=true;
  $('version-content').hidden=$('version-content').disabled=$('follow-options').hidden=false;
  fillVersion(item.version.fields,false);$('follow-all').checked=true;
  $('season').replaceChildren(...(item.seasons||[]).filter(v=>v.seasonNumber>0).map(v=>new Option('第 '+v.seasonNumber+' 季',v.seasonNumber)));
  syncFollowMode();$('follow-dialog').showModal();
}
$('follow-dialog').addEventListener('close',()=>{versionGeneration++;});
function releaseDownload(item, tv) {
  // Reuse the control while filters redraw this result, including during a submission.
  if (item.downloadButton) return item.downloadButton;
  const title = tv ? '下载此资源' : '下载';
  const button = node('button', undefined, tv ? undefined : 'primary', 'download');
  const label = node('span', title);
  button.append(label);
  button.onclick = async () => {
    button.disabled = true;
    label.textContent = '正在提交…';
    try {
      const result = tv ? await api('download-release', {release_id: item.id}) : await api('download', {id: item.id});
      label.textContent = '已提交';
      notice(result.message, false, '查看任务', () => show('tasks'));
    } catch (error) {
      label.textContent = title;
      button.disabled = false;
      notice(error.message, true);
    }
  };
  item.downloadButton = button;
  return button;
}
function render() {
  const filtered=Boolean($('sort-order').value!=='size'||$('zero-last').checked||$('resolution').value||$('codec').value||$('site').value||$('free').checked);
  $('reset-filters').hidden=!filtered;
  const values=items.filter(i=>(!$('resolution').value||i.resolution===$('resolution').value)&&(!$('codec').value||i.codec===$('codec').value)&&(!$('site').value||i.site===$('site').value)&&(!$('free').checked||i.free));
  const sort=$('sort-order').value;
  if (sort!=='size'||$('zero-last').checked) values.sort((a,b)=>{
    if($('zero-last').checked && (a.seeders===0)!==(b.seeders===0)) return a.seeders===0?1:-1;
    if(sort==='seeds')return (b.seeders??-1)-(a.seeders??-1)||a.size-b.size;
    return sort==='large'?b.size-a.size:a.size-b.size;
  });
  const active=[$('resolution').value||'全部清晰度',$('codec').value,$('site').value,$('free').checked?'仅免费':'',
    sort==='size'?'':$('sort-order').selectedOptions[0].textContent,$('zero-last').checked?'零做种后置':''].filter(Boolean);
  $('toggle-filters').textContent='筛选 · '+active.join(' · ');
  $('search-warning').textContent=searchWarnings.join(' '); $('search-warning').hidden=!searchWarnings.length;
  $('tv-download-note').hidden=kind!=='tv'||!items.length;
  $('results').replaceChildren();
  if(!items.length){
    $('result-count').textContent='0 个结果';
    $('results').append(node('p','没有找到相关资源。可尝试英文原名、简短关键词，或在设置中检查搜索站点。','empty','search'));
    return;
  }
  $('result-count').textContent=values.length===items.length?`${values.length} 个结果`:values.length?`显示 ${values.length} / 共 ${items.length} 个结果`:`显示 0 / 共 ${items.length} 个结果`;
  if(!values.length){
    const empty=node('div',undefined,'empty');
    const clear=node('button','显示全部资源 ('+items.length+')');clear.type='button';clear.onclick=resetFilters;
    empty.append(node('p','当前筛选条件下没有匹配结果。'),clear);
    $('results').append(empty);
    return;
  }
  values.forEach(item=>{
    const el=row(item.title,[item.episodes,item.resolution,item.source,item.codec,kind==='tv'?(item.group||'发布组待识别'):'',item.site,size(item.size),`做种 ${item.seeders??'未知'}`,item.free?'免费':'']);
    if(item.seeders===0)el.classList.add('no-seeders');
    const content=el.firstChild;
    const heading=content.querySelector('h3');
    const name=node('span',item.title,'release-name');
    heading.lastChild.replaceWith(name);
    if(item.subtitle){
      const subtitle=node('p',item.subtitle,'row-description');
      content.insertBefore(subtitle,heading.nextSibling);
    }
    if(item.labels?.length){
      const labels=node('div',undefined,'release-labels');
      item.labels.forEach(v=>labels.append(node('span',v,'release-label')));
      content.append(labels);
    }
    if(item.categories)content.append(node('small',item.categories,'release-category'));
    const expand=node('details',undefined,'release-details');
    expand.append(node('summary','完整资源名与标签'));
    expand.setAttribute('aria-label','完整资源名与标签');
    expand.ontoggle=()=>{
      el.classList.toggle('show-details',expand.open);
      expand.firstChild.textContent=expand.open?'收起详情':'完整资源名与标签';
    };
    content.append(expand);
    if(kind==='tv'){
      const follow=node('button','按此版本追更','primary','follow');follow.onclick=()=>action(follow,()=>openResource(item));
      const actions=node('div',undefined,'row-actions');actions.append(releaseDownload(item,true),follow);el.append(actions);
    }else{
      el.append(releaseDownload(item,false));
    }
    $('results').append(el);
  });
}
async function openEpisodes(item) {
  clearTimeout(episodeTimer); episodeGeneration++; episodeDeadline = Date.now() + 120000;
  episodeTarget = item; episodeSeries = null; episodeItems = []; episodeVersionReady=false; episodeInitialSeason=true; selectedEpisodes.clear();
  $('episodes-title').textContent = item.title + ' · 选集下载'; $('episode-notice').hidden = true;
  $('episode-list').replaceChildren(); $('download-episodes').disabled = true; $('select-season').disabled = true;
  $('episode-season').replaceChildren(); $('episodes-dialog').showModal(); await loadEpisodes();
}
async function loadEpisodes(generation = episodeGeneration) {
  clearTimeout(episodeTimer);
  const target = episodeTarget;
  $('episode-loading').hidden = false; $('episode-list').setAttribute('aria-busy', 'true');
  try {
    const result = await api('episodes', {id: target.id, quality: '1080p'});
    if (generation !== episodeGeneration || !$('episodes-dialog').open) return;
    episodeSeries = result.series_id; episodeItems = result.items; episodeVersionReady=result.version_ready===true; if(!episodeVersionReady){$('episode-notice').textContent='该剧尚无有效版本规则，请先在剧集／综艺搜索中选择资源并保存版本。';$('episode-notice').hidden=false;}else if($('episode-notice').textContent.startsWith('该剧尚无有效版本规则'))$('episode-notice').hidden=true;
    const season = $('episode-season').value;
    const seasons = [...new Set(episodeItems.map(e => e.seasonNumber))].sort((a, b) => a - b);
    $('episode-season').replaceChildren(...seasons.map(v => new Option(`第 ${v} 季`, v)));
    if (!episodeInitialSeason && seasons.includes(Number(season))) {
      $('episode-season').value = season;
    } else if (seasons.length) {
      const preferred = seasons.find(s => episodeItems.some(e => e.seasonNumber === s && !e.hasFile && !e.archived && !e.downloading));
      $('episode-season').value = String(preferred ?? seasons[0]);
      episodeInitialSeason = false;
    }
    selectedEpisodes = new Set([...selectedEpisodes].filter(id => episodeItems.some(e => e.id === id && !e.hasFile && !e.archived && !e.downloading)));
    renderEpisodes();
    if (!episodeItems.length && Date.now() < episodeDeadline) {
      episodeTimer = setTimeout(() => loadEpisodes(generation).catch(e => notice(e.message, true)), 1500);
    } else {
      $('episode-loading').hidden = true; $('episode-list').setAttribute('aria-busy', 'false');
    }
  } catch (error) {
    if (generation !== episodeGeneration || !$('episodes-dialog').open) return;
    $('episode-loading').hidden = true; $('episode-list').setAttribute('aria-busy', 'false');
    throw error;
  }
}
$('episodes-dialog').addEventListener('close', () => { episodeGeneration++; clearTimeout(episodeTimer); $('episode-loading').hidden = true; });
function renderEpisodes() {
  $('episode-list').replaceChildren();
  const values = episodeItems.filter(e => e.seasonNumber === Number($('episode-season').value)).sort((a,b) => a.episodeNumber - b.episodeNumber);
  if (!values.length) $('episode-list').append(node('p', Date.now() < episodeDeadline ? '正在同步剧集信息，完成后会自动显示。' : '元数据获取较慢，请稍后重试。', 'muted'));
  values.forEach(e => { const label = node('label', undefined, 'episode-option'), input = node('input'); input.type = 'checkbox'; input.value = e.id; input.disabled = e.hasFile || e.archived || e.downloading || !episodeVersionReady; input.checked = selectedEpisodes.has(e.id); input.onchange = () => { if (input.checked) selectedEpisodes.add(e.id); else selectedEpisodes.delete(e.id); renderSeasonToggle(values); updateEpisodeButton(); }; label.append(input, node('span', `第 ${e.episodeNumber} 集 · ${e.title || '未命名'}` + (e.archived ? '（云端已有）' : e.hasFile ? '（本地已有）' : e.downloading ? '（下载中）' : ''))); $('episode-list').append(label); });
  renderSeasonToggle(values);
  updateEpisodeButton();
}
function renderSeasonToggle(values) {
  const selectable = values.filter(e => !e.hasFile && !e.archived && !e.downloading && episodeVersionReady);
  const allSelected = selectable.length > 0 && selectable.every(e => selectedEpisodes.has(e.id));
  $('select-season').disabled = !selectable.length;
  $('select-season').textContent = allSelected ? '取消本季全选' : '全选本季';
}
function updateEpisodeButton() { $('download-episodes').disabled = $('episode-fields').disabled || !selectedEpisodes.size || !episodeVersionReady; $('download-episodes').textContent = selectedEpisodes.size ? `下载所选 ${selectedEpisodes.size} 集` : '下载所选集数'; }
$('episode-season').onchange = renderEpisodes;
$('refresh-episodes').onclick = () => { episodeDeadline = Date.now() + 120000; return action($('refresh-episodes'), () => loadEpisodes()); };
$('cancel-episodes').onclick = () => $('episodes-dialog').close();
async function submitSelection(form, path, body, current) {
  const dialog = form.closest('dialog'), fields = form.querySelector('.selection-fields');
  const submit = form.querySelector('.dialog-actions .primary'), back = form.querySelector('.dialog-actions [type=button]');
  if (fields.disabled || submit.disabled) return;
  fields.disabled = submit.disabled = true;
  back.textContent = '关闭';
  const status = form.querySelector('[role=alert]');
  status.textContent = path === 'follow' ? '正在保存。关闭后可到“我的追剧”查看。' : '正在提交所选集数。关闭后可到“下载任务”查看。';
  status.hidden = false;
  const reset = () => { fields.disabled = false; back.textContent = '取消'; };
  dialog.addEventListener('close', reset, {once:true});
  try {
    const result = await api(path, body);
    if (dialog.open && current()) return result;
  } catch (error) {
    if (dialog.open && current()) notice(error.message, true);
  } finally {
    if (dialog.open && current()) {
      dialog.removeEventListener('close', reset);
      reset();
      if (path === 'follow') submit.disabled = false;
      else updateEpisodeButton();
    }
  }
}
$('episodes-form').onsubmit = async event => {
  event.preventDefault();
  const generation = episodeGeneration;
  const body = {series_id: episodeSeries, episode_ids: [...selectedEpisodes]};
  const result = await submitSelection(event.currentTarget, 'download-episodes', body, () => generation === episodeGeneration);
  if (result?.unknown) {
    selectedEpisodes = new Set(result.unsent);
    renderEpisodes();
    const pending = new Set(result.unknown);
    const numbers = episodeItems.filter(e=>pending.has(e.id)).map(e=>'S'+e.seasonNumber+'E'+e.episodeNumber);
    notice(result.message + ' 待核对：' + numbers.join('、'), true);
    return;
  }
  if (result) {
    $('episodes-dialog').close();
    notice(result.message, false, '查看任务', () => show('tasks'));
  }
};
['resolution', 'codec', 'site', 'free', 'zero-last', 'sort-order'].forEach(id => $(id).onchange = render);
$('cancel-follow').onclick = () => $('follow-dialog').close();
$('follow-form').onsubmit=async event=>{
  event.preventDefault();
  const generation=versionGeneration;
  const mode=followMode(),id=following,title=selectedCandidate()?.title || $('series-title').textContent;
  const body={id,mode,season:Number($('season').value)};
  if(selectedRelease)Object.assign(body,{release_id:selectedRelease.id,fields:currentVersionFields(),replace:replacingVersion()});
  const result=await submitSelection(event.currentTarget,'follow',body,()=>generation===versionGeneration);
  if(!result)return;
  $('follow-dialog').close();notice(result.message||'版本规则已保存。');
  // The list only auto-polls while episodes sync, so show the new rule and monitoring state now.
  if(currentView==='series')series().catch(e=>notice(e.message,true));
  if(mode==='manual')await action(null,()=>openEpisodes({id,title}));
};
const setupSteps = ['account', 'cloud', 'indexer'];
let setupState = null, setupUser = '', setupBusy = false, setupSeen = false;

function clearSetupSecrets() {
  for (const id of ['setup-current-password', 'setup-password', 'setup-token']) $(id).value = '';
}

function setupFeedback(message = '', error = false) {
  const feedback = $('setup-feedback');
  feedback.textContent = message;
  feedback.hidden = !message;
  feedback.classList.toggle('warning-text', error);
}

function displaySetup(step, focus = false) {
  for (const button of document.querySelectorAll('[data-setup-step]')) {
    const name = button.dataset.setupStep;
    const done = setupState[name];
    button.querySelector('small').textContent = done ? '已完成' : '待设置';
    button.classList.toggle('complete', done);
    if (name === step) button.setAttribute('aria-current', 'step');
    else button.removeAttribute('aria-current');
  }
  for (const form of document.querySelectorAll('[data-setup-panel]')) form.hidden = form.dataset.setupPanel !== step;
  $('setup-finished').hidden = Boolean(step);
  $('setup-later').hidden = !setupSteps.some(name => !setupState[name]);
  if (focus) (step ? $('setup-' + step) : $('setup-finished')).querySelector('h3').focus();
}

function syncSetup(state, advance) {
  if (playbackServer || !state || !setupSteps.every(key => typeof state[key] === 'boolean')) return;
  setupState = state;
  const step = setupSteps.find(name => !state[name]);
  const initial = !setupSeen;
  if (initial) {
    setupSeen = true;
    $('advanced-settings').open = false;
  }
  // Focus refreshes may update the step badges, but must not replace a form being edited.
  const active = document.querySelector('[data-setup-step][aria-current=step]')?.dataset.setupStep;
  const next = advance || initial ? step : active || step;
  if (initial || step || advance) {
    $('setup-expand').hidden = Boolean(next) || advance;
    $('setup-guide').hidden = !$('setup-expand').hidden;
  }
  displaySetup(next, advance && currentView === 'settings');
  if (initial && step && currentView === 'search') show('settings');
}
$('setup-expand').onclick = () => {
  $('setup-expand').hidden = true;
  $('setup-guide').hidden = false;
  displaySetup(undefined, true);
};

function updateAccountMode() {
  const change = $('setup-account').elements['setup-account-mode'].value === 'change';
  $('setup-new-credentials').hidden = !change;
  $('setup-username').disabled = $('setup-password').disabled = !change;
  $('setup-password').value = '';
}
$('setup-account').elements['setup-account-mode'].forEach(input => input.onchange = updateAccountMode);

for (const button of document.querySelectorAll('[data-setup-step]')) button.onclick = () => {
  clearSetupSecrets();
  setupFeedback();
  displaySetup(button.dataset.setupStep, true);
};
$('setup-later').onclick = $('setup-search').onclick = () => {
  clearSetupSecrets();
  show('search');
  $('query').focus();
};

for (const form of document.querySelectorAll('[data-setup-panel]')) form.onsubmit = async event => {
  event.preventDefault();
  if (setupBusy) return;
  const session = csrf, step = form.dataset.setupPanel;
  const button = form.querySelector('[type=submit]');
  let body = {};
  if (step === 'account') {
    const change = !$('setup-new-credentials').hidden;
    const current = $('setup-current-password').value;
    body = change ? {username: $('setup-username').value.trim(), password: $('setup-password').value, current_password: current}
                  : {username: setupUser, password: current};
  } else if (step === 'cloud') {
    body = {refresh_token: $('setup-token').value.trim()};
  }
  setupBusy = true;
  button.disabled = true;
  for (const control of document.querySelectorAll('[data-setup-step]')) control.disabled = true;
  setupFeedback('正在验证，请稍候…');
  try {
    const result = await api('onboarding-' + step, body);
    if (session !== csrf) return;
    if (!result.complete) { setupFeedback(result.message || '验证未通过，请核对后重试。', true); return; }
    clearSetupSecrets();
    if (result.reauthenticate) {
      try { sessionStorage.setItem('cinema-setup-login', body.username); } catch {}
      signedIn(false);
      return;
    }
    await status(true, true);
    if (session === csrf) setupFeedback(result.message || '已验证并保存。');
  } catch (error) {
    if (session === csrf) setupFeedback(error.message, true);
  } finally {
    setupBusy = false;
    button.disabled = false;
    for (const control of document.querySelectorAll('[data-setup-step]')) control.disabled = false;
  }
};

let statusRequest = null, statusGeneration = 0, lastStatus = '', qbCredentialsNeeded=null, openlistCredentialsNeeded=null;
$('days').addEventListener('input',()=>{$('days').dataset.edited='1';});
function status(force = false, advance = false) {
  if (!force && statusRequest) return statusRequest;
  const generation = ++statusGeneration;
  statusRequest = loadStatus(generation, advance).catch(error => {
    if (generation !== statusGeneration) return;
    $('health-stale').textContent = '检查未完成，请刷新重试。' + (lastStatus ? '以下为 ' + lastStatus + ' 的检查结果。' : '');
    $('health-stale').hidden = false;
    throw error;
  }).finally(() => { if (generation === statusGeneration) statusRequest = null; });
  return statusRequest;
}
function locateCheck(key) {
  const target = document.querySelector('[data-check="' + key + '"]');
  if (!target || target.hidden) return;
  $('advanced-settings').open = true;
  target.tabIndex = -1;
  target.focus({preventScroll:true});
  target.scrollIntoView({block:'center'});
}
async function loadStatus(generation, advance) {
  const revision=mountRevision;
  const s = await api('status');
  if (generation !== statusGeneration) return;
  let setup = s.onboarding;
  if (!playbackServer && !setup && (!setupSeen || advance)) {
    // Older paired servers only return wizard state on a separate route.
    try { setup = await api('onboarding'); } catch { /* health checks remain useful */ }
    if (generation !== statusGeneration) return;
  }
  syncSetup(setup, advance);
  lastStatus = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  $('health-stale').hidden = true;
  if (!$('days').dataset.edited && document.activeElement !== $('days')) $('days').value = s.settings.retention_days;
  if (revision===mountRevision) setActiveMount(s.cloud_mount || '/aliyun');
  if (s.credentials.openlist !== openlistCredentialsNeeded) { $('openlist-credentials').open=s.credentials.openlist; openlistCredentialsNeeded=s.credentials.openlist; }
  if (s.credentials.qb !== qbCredentialsNeeded) { $('download-credentials').open=s.credentials.qb; qbCredentialsNeeded=s.credentials.qb; }
  const names = {metadata:'Emby 刮削', playback:'播放端 Emby', uploader:'上传服务', cloud: '阿里云盘', downloader: '下载器', indexers: '搜索站点', television: '追剧连接', retention: '保留时间'};
  const missing = Object.entries(s.checks).filter(([,v]) => !v.complete);
  const links = $('health-links');
  const focused = document.activeElement?.dataset.issue;
  links.replaceChildren();
  for (const [key,check] of missing) {
    const link = node('button', names[key] || key, 'quiet');
    link.dataset.issue = key;
    link.append(node('span',check.message),node('strong','查看'));
    link.onclick = () => locateCheck(key);
    links.append(link);
  }
  $('health-issues').hidden = !missing.length;
  if (focused) (Array.from(links.children).find(v=>v.dataset.issue===focused) || $('refresh-settings')).focus({preventScroll:true});
  const native = {qb:'qBittorrent', openlist:'OpenList', prowlarr:'Prowlarr', sonarr:'Sonarr'};
  const unavailable = (s.native_unavailable || []).map(k=>native[k]).filter(Boolean);
  $('native-issues').hidden = !unavailable.length || Boolean(playbackServer) || ['127.0.0.1','localhost','[::1]'].includes(location.hostname);
  $('native-issues').textContent = unavailable.join('、')+' 最近一次后台登录未成功。请检查服务连接，稍后从高级设置重新打开。';
  missingConfigCount = missing.length;
  $('nav-warning').hidden = !missing.length; syncConfigWarning();
  $('config-warning-text').textContent = `有 ${missing.length} 项配置未完成或连接异常：${missing.map(([k]) => names[k]).join('、')}。点击设置处理。`;
  document.querySelectorAll('[data-check]').forEach(el => { const check = s.checks[el.dataset.check]; el.hidden = !check; if (!check) return; el.classList.toggle('incomplete', !check.complete); el.classList.toggle('complete', check.complete); el.replaceChildren(); if (!check.complete) { const icon = $('nav-warning').cloneNode(true); icon.removeAttribute('id'); icon.hidden = false; el.append(icon); } el.append(node('span', check.message)); });
  $('cleanup-state').textContent = `已清理 ${s.cleanup.done} 个任务，${(s.cleanup.pending||0)+(s.cleanup.deferred||0)} 个等待复核。无法确认云端文件或本地关联的任务会保留。` + ((s.cleanup.reasons||[]).length?' '+s.cleanup.reasons.join('；')+'。':'') + (s.cleanup.last ? ' 上次清理：' + new Date(s.cleanup.last * 1000).toLocaleString('zh-CN') : '');
}
$('config-warning').onclick = async () => {
  await show('settings');
  if (currentView !== 'settings') return;
  const links = $('health-links').children;
  if (links.length === 1) locateCheck(links[0].dataset.issue);
  else if (links.length) $('health-title').focus();
};
$('refresh-settings').onclick = () => action($('refresh-settings'), () => status(true));
$('metadata-defaults').onclick = () => action($('metadata-defaults'), async () => {notice((await api('metadata-defaults', {})).message);await status(true);});
let mountEntries=null, mountBusy=false, connecting=false, activeMount='/aliyun', mountRevision=0;
function setActiveMount(path) {
  if (activeMount!==path && $('mount-path').value===activeMount) {
    $('mount-path').value=path;
    $('mount-token').value='';
  }
  activeMount=path;
  $('active-mount').textContent=path;
  updateMountControls();
}
function updateMountControls() {
  const path=$('mount-path').value.trim();
  const valid=/^\/[\p{L}\p{N}][\p{L}\p{N}._-]{0,63}$/u.test(path) && !path.toLowerCase().includes('.balance');
  const entry=mountEntries?.find(item=>item.path.toLowerCase()===path.toLowerCase());
  const eligible=entry?.eligible && entry.path===path;
  $('mount-choice').value=entry?.path===path?path:'';
  const busy=mountBusy || connecting;
  $('connect-services').disabled=$('mount-path').disabled=$('list-mounts').disabled=$('mount-choice').disabled=busy;
  $('mount-token-field').hidden=!valid || Boolean(entry);
  $('mount-token').disabled=busy || $('mount-token-field').hidden;
  if ($('mount-token-field').hidden) $('mount-token').value='';
  const create=valid && !entry && Boolean(mountEntries || $('mount-token').value);
  $('mount-token').required=create;
  $('save-mount').disabled=busy || !valid || Boolean(entry && !eligible);
  $('save-mount').textContent=create?'新建并启用挂载':path===activeMount?'核验当前挂载':'核验并启用挂载';
  let hint='已有挂载可直接核验。新建时填写此挂载的阿里云盘 Open 刷新令牌。';
  if (!valid) hint='请输入单级路径，例如 /aliyun-media。名称最长 64 个字符，以字母或数字开头。';
  else if (entry) hint=eligible?'已找到阿里云盘 Open 挂载，可直接核验连接。':'此路径已占用或无法核验，请从清单选择可用挂载或输入其他路径。';
  else if (mountEntries) hint='清单中没有此路径。填写刷新令牌后可新建挂载。';
  $('mount-hint').textContent=hint;
  $('mount-hint').className=(!valid || (entry && !eligible))?'warning-text':'muted';
}
function mountFeedback(message, error=false) {
  $('mount-feedback').textContent=message;
  $('mount-feedback').className=error?'warning-text':'muted';
  $('mount-feedback').hidden=false;
}
function applyMountList(entries) {
  mountEntries=entries;
  $('mount-choice').replaceChildren(new Option('手动输入路径',''),...entries.map(m=>
    new Option(m.path+(m.eligible?'':'（已占用或不可用）'),m.path)));
  $('mount-choices').hidden=!entries.length;
}
$('mount-path').oninput=()=>{
  $('mount-token').value='';
  $('mount-feedback').hidden=true;
  updateMountControls();
};
$('mount-choice').onchange=()=>{
  $('mount-path').value=$('mount-choice').value;
  $('mount-path').oninput();
  if (!$('mount-path').value) $('mount-path').focus();
};
$('mount-token').oninput=updateMountControls;
async function manageMount(listOnly) {
  if (mountBusy || connecting || (!listOnly && $('save-mount').disabled)) return;
  const account=csrf, path=$('mount-path').value.trim();
  const body={openlist_username:$('openlist-user').value,openlist_password:$('openlist-password').value};
  if (!listOnly) {
    body.expected_mount=activeMount;
    body.mount_path=path;
    if (!$('mount-token').disabled && $('mount-token').value) body.refresh_token=$('mount-token').value;
  }
  mountBusy=true;
  updateMountControls();
  mountFeedback(listOnly?'正在读取已有挂载…':'正在核验云盘挂载…');
  try {
    const result=await api(listOnly?'cloud-mounts':'cloud-mount',body);
    if (account!==csrf) return;
    if (listOnly) {
      applyMountList(result.mounts);
      mountFeedback(result.mounts.length?'已读取 '+result.mounts.length+' 个挂载。':'尚未配置挂载，可输入路径新建。');
    } else {
      $('mount-token').value='';
      mountRevision++;
      setActiveMount(result.path);
      if (mountEntries) applyMountList([...mountEntries.filter(m=>m.path!==result.path),{path:result.path,eligible:true}]);
      mountFeedback(result.message);
      status(true).catch(error=>notice(error.message,true));
    }
  } catch (error) {
    if (account===csrf) {
      mountFeedback(error.message,true);
      if (error.status===409) status(true).catch(()=>{});
    }
  } finally {
    mountBusy=false;
    updateMountControls();
  }
}
$('list-mounts').onclick=()=>manageMount(true);
$('mount-form').onsubmit=event=>{event.preventDefault();manageMount(false);};
updateMountControls();
$('cloud-form').onsubmit = async event => {
  event.preventDefault();
  if (mountBusy || connecting) return;
  connecting=true;
  updateMountControls();
  try {
    const r=await api('configure',{expected_mount:activeMount,openlist_username:$('openlist-user').value,
      openlist_password:$('openlist-password').value,
      qb_username:$('qb-user').value,qb_password:$('qb-password').value});
    $('openlist-password').value=$('qb-password').value='';
    notice(r.message);
    await status(true);
  } catch (error) {
    notice(error.message,true);
    if (error.status===409) status(true).catch(()=>{});
  } finally {
    connecting=false;
    updateMountControls();
  }
};
$('retention-form').onsubmit = event => { event.preventDefault(); action(event.submitter || $('retention-form').querySelector('button'), async () => { notice((await api('settings', {retention_days: Number($('days').value)})).message); delete $('days').dataset.edited; await status(true); }); };
function chooseVersionForSeries(series){
  show('search');document.querySelector('[name=kind][value=tv]').checked=true;$('query').value=series.title;$('search-form').requestSubmit();
}
let seriesBusy=false, seriesAgain=false, seriesPreparing=false;
async function series(){
  if(seriesBusy){seriesAgain=true;return;}seriesBusy=true;seriesAgain=false;
  const list=$('series-list'), refresh=$('series-refresh-status');
  const hadRows=list.querySelector('.series-row,.empty')!==null;
  if(!hadRows)list.replaceChildren(loadingNode('正在读取追剧列表…'));
  try{
    const r=await api('series');
    const openMenus=new Set([...list.querySelectorAll('.more-actions[open]')].map(e=>e.dataset.seriesId));
    list.replaceChildren();
    seriesPreparing=Boolean(r.titles_pending)||r.items.some(s=>s.preparing);
    if(!r.items.length)list.append(node('p','还没有追剧。搜索剧集／综艺，选择资源版本后开始追更。','empty','tv'));
    r.items.forEach(s=>{
      // A series without a rule needs one chosen; a rule Sonarr no longer matches needs repair.
      const valid=s.version?.valid===true, unchosen=!valid&&s.version?.reason==='missing';
      const el=row(s.title,[s.original_title,s.year,`已归档 ${s.archived||0} 集`,!valid?(unchosen?'待选版本':'规则异常'):s.preparing?'同步集数中':s.monitored?'追更中':'已暂停',s.nextAiring?'下次更新 '+new Date(s.nextAiring).toLocaleDateString('zh-CN'):'暂无下次播出时间'],'series-row');
      el.firstChild.append(node('p',valid?'版本条件：'+versionSummary(s.version.fields):(unchosen?'尚未选择资源版本。':'版本规则已失效。')+(s.monitored?'Sonarr 仍在监控，请暂停追更或重新选择版本。':'当前已暂停，请先选择版本再选集下载或恢复追更。'),valid?'row-description':'warning-text'));
      const more=node('details',undefined,'more-actions'), summary=node('summary','更多'), menu=node('div');
      more.dataset.seriesId=String(s.id); more.open=openMenus.has(String(s.id)); more.append(summary,menu);
      // Pick the side before opening: 'toggle' fires asynchronously, after the menu could paint off-screen.
      summary.addEventListener('click',()=>{if(!more.open)menu.classList.toggle('align-left',more.getBoundingClientRect().right<210);});
      more.addEventListener('toggle',()=>{
        if(!more.open)return;
        document.querySelectorAll('.more-actions[open]').forEach(other=>{if(other!==more)other.open=false;});
      });
      const change=valid?node('button','更换版本'):node('button','选择版本','primary','follow');change.onclick=()=>{more.open=false;chooseVersionForSeries(s);};
      const select=node('button','选集下载',undefined,'download');select.onclick=()=>action(select,()=>openEpisodes({id:String(s.tvdbId),title:s.title}));
      const scope=node('button','设置追更范围');scope.onclick=()=>{more.open=false;openFollow(s);};
      const actions=node('div',undefined,'row-actions');
      // Without a valid rule, episode download and scope are unavailable, so the fix is the visible action.
      if(valid){actions.append(select);menu.append(scope,change);}else actions.append(change);
      actions.append(more);
      if(valid||s.monitored){
        const pause=node('button',s.monitored?'暂停追更':'恢复追更',undefined,s.monitored?'pause':'play');
        pause.disabled=!s.monitored&&(!valid||s.preparing);
        pause.onclick=()=>action(pause,async()=>{notice((await api('monitor',{id:s.id,monitored:!s.monitored})).message);await series();});
        actions.prepend(pause);
      }
      const remove=node('button','删除追剧','quiet danger','trash');remove.onclick=async()=>{more.open=false;if(await confirmAction('删除追剧',`删除《${s.title}》的追剧？停止自动追更并从列表移除；已有文件和正在下载的任务保留。`,'确认删除'))return action(remove,async()=>{const res=await api('remove-series',{id:s.id});await series();notice(res.message);$('refresh-series').focus();});};menu.append(remove);
      el.append(actions);list.append(el);
    });
    refresh.textContent='更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  } catch(error) {
    if(!hadRows)list.replaceChildren();
    refresh.textContent=hadRows?'刷新失败，仍显示上次结果。':'暂时无法读取追剧列表，请刷新重试。';
    throw error;
  } finally {seriesBusy=false;if(seriesAgain){seriesAgain=false;series().catch(()=>{});}}
}
document.addEventListener('click',event=>{document.querySelectorAll('.more-actions[open]').forEach(el=>{if(!el.contains(event.target))el.open=false;});});
document.addEventListener('keydown',event=>{if(event.key==='Escape')document.querySelectorAll('.more-actions[open]').forEach(el=>el.open=false);});
const uploadStates={pending:'等待上传',uploading:'提交上传中',queued:'上传中',uploaded:'校验完成，等待发布',moving:'发布确认中',published:'已发布到云盘',failed:'上传未完成',cancelled:'已取消，文件保留'};
const qbStates={downloading:'下载中',stalledDL:'等待连接',metaDL:'获取资源信息',queuedDL:'排队下载',stoppedDL:'下载已暂停',pausedDL:'下载已暂停',checkingDL:'下载校验中',error:'下载出错',missingFiles:'源文件缺失'};
const seedStates={uploading:'做种中',stalledUP:'等待做种连接',queuedUP:'排队做种',forcedUP:'做种中',stoppedUP:'做种已暂停',pausedUP:'做种已暂停',checkingUP:'做种文件校验中',error:'下载器出错',missingFiles:'本地文件缺失'};
const episodeTitle=name=>name.match(/S\d{1,2}[ ._-]*E\d{1,4}(?:-E?\d{1,4}|E\d{1,4})*/i)?.[0].toUpperCase()||name;
function awaitingArchiveCheck(u) {
  return u.state === 'queued' && u.terminal_proven && u.error;
}
function uploadRow(u, compact=false, short=false) {
  const name=u.dest.split('/').pop();
  const check=awaitingArchiveCheck(u);
  const retry=u.retry_at&&u.retry_at*1000>Date.now()&&!['published','cancelled','failed'].includes(u.state)
    ?'下次重试 '+new Date(u.retry_at*1000).toLocaleTimeString('zh-CN',{hour12:false}):'';
  const el=row(short?episodeTitle(name):name,[u.dest.split('/')[2]==='TV'?'剧集／综艺':'电影',check?'等待归档复核':uploadStates[u.state]||'处理中',u.state==='queued'&&!check?`${Number(u.progress||0).toFixed(1)}%`:'',u.queue_position?`排队第 ${u.queue_position} 个文件`:'',u.error_message,retry],'upload-row');
  el.firstChild.firstChild.title=name;
  el.firstChild.firstChild.hidden=compact;
  if(check||u.state==='failed'||u.error==='upload_unconfirmed'||u.error==='move_pending'){
    const b=node('button',u.state==='failed'?'重新上传':'重新检查');b.dataset.taskControl=u.id+':retry';
    b.onclick=()=>action(b,async()=>{notice((await api('retry-upload',{id:u.id})).message);await tasks();});el.append(b);
  }
  if(['openlist_code_401','openlist_code_403'].includes(u.error)){const b=node('button','重新连接云盘');b.dataset.taskControl=u.id+':reconnect';b.onclick=()=>show('settings');el.append(b);}
  return el;
}
let tasksAgain=false, taskTarget=null, tasksBusy=false, taskScope='', taskPreview=0, taskSubmitting=false;
const actionErrors={task_control_failed:'下载器或追更服务尚未确认，请刷新后重试',task_waiting_for_upload:'等待云盘任务结束后继续处理',upload_unconfirmed:'旧上传状态尚未确认，请检查云盘任务',task_waiting_for_import:'等待站点搜索或剧集入库结束',cleanup_waiting_for_stop:'等待下载器停止',cleanup_waiting_for_removal:'等待下载器移除任务',cleanup_waiting_for_files:'等待本地文件删除完成',cleanup_shared_file:'文件与其他任务共用，已保留；请在高级管理核对',task_changed:'资源已变化，请核对新清单后重新确认',delete_scope_required:'旧删除请求缺少确认清单，请重新预览并确认',cleanup_local_unverified:'无法确认剩余文件的归属，已保留',cleanup_episode_changed:'Sonarr 文件与确认记录不符，已暂停删除',delete_all_not_configured:'Emby 维护连接或索引目录未就绪，尚未完成删除',delete_all_unverified:'缺少云端归属校验记录，保留文件等待核对',delete_all_unsafe_index:'索引内容或备份存在变化，保留索引等待核对',delete_all_waiting_cloud:'等待云盘确认原件已移除',delete_all_waiting_scan:'云端和索引已清理，等待 Emby 扫描完成',delete_all_local_changed:'本地文件内容已变化，已保留，等待核对',remote_hash_mismatch:'云端文件已被替换，已停止以免误删新版本',remote_size_mismatch:'云端文件与归档记录不符，已停止以免误删',remote_hash_unavailable:'云盘校验信息不完整，保留文件等待核对'};
function keepRemaining(id){
  const keep=node('button','保留剩余文件并结束');
  keep.dataset.taskControl=id+':keep';
  keep.onclick=()=>action(keep,async()=>{
    notice((await api('task-action',{id,action:'keep-remaining'})).message);
    await tasks();
  });
  return keep;
}
const downloadStopped = r => ['stoppedDL','pausedDL','stoppedUP','pausedUP'].includes(r.state);
function taskStats(group) {
  if(group.stats)return group.stats;
  const jobs=group.uploads||[];
  return {total:jobs.length,published:jobs.filter(u=>u.state==='published').length,
    videos:jobs.filter(u=>!u.parent_id&&u.state==='published').length,
    cancelled:jobs.filter(u=>u.state==='cancelled').length,failed:jobs.filter(u=>u.state==='failed').length,
    checks:jobs.filter(awaitingArchiveCheck).length};
}
function taskState(group, unfinished) {
  const {action, resources} = group, stats=taskStats(group);
  if (action?.state === 'blocked') return '操作待核对';
  if (action?.state === 'pending') return action.action === 'delete' ? '删除处理中' : '取消处理中';
  const resourceActions=Object.values(group.resource_actions||{});
  if (action?.error||resourceActions.some(a=>a.state==='blocked'||a.error)) return '操作待核对';
  const pending=resourceActions.find(a=>a.state==='pending');
  if (pending) return pending.action==='delete'?'删除处理中':'取消处理中';
  if (resources.some(r => ['error','missingFiles'].includes(r.state))) return '下载异常';
  if (resources.some(r=>r.files_unavailable)) return '清单暂不可用';
  if (stats.failed) return '归档失败';
  if (stats.checks) return '等待归档复核';
  if (stats.total && stats.total===stats.published && !unfinished.length && !group.waiting_video) return '已发布到云盘';
  if (action?.action === 'cancel' || (!group.waiting_video && !unfinished.length && stats.total && stats.total===stats.cancelled)) return '已取消';
  if (unfinished.length) {
    if (unfinished.every(downloadStopped)) return '下载已暂停';
    const first = unfinished[0].state;
    return unfinished.every(r => r.state === first) ? (qbStates[first] || '下载中') : '下载中';
  }
  if (stats.total > stats.published + stats.cancelled) return '归档中';
  if (stats.published) return '部分已发布';
  // Sonarr must import tracked episodes first; other downloads go straight to the uploader.
  if (group.waiting_video) return group.tvdb_id ? '等待导入' : '等待上传';
  return '未发现可归档视频';
}
function taskButtons(target, status, disabled=false, secondary=null) {
  const box=node('div',undefined,'task-actions');
  disabled=disabled||status?.reconciling||status?.must_finish;
  const resources=target.resources||[target],unfinished=resources.filter(r=>r.progress<1),downloading=unfinished.length>0;
  const stats=taskStats(target),archiving=target.waiting_video||stats.total>stats.published;
  const cancelled=status?.action==='cancel'||stats.cancelled>0;
  const paused=downloading&&unfinished.every(downloadStopped);
  const retryResume=status?.action==='resume'&&!!status?.error;
  const pause=downloading&&!paused&&!retryResume;
  const resumeLabel=retryResume?'重试继续':downloading?(paused?'继续下载':'暂停下载'):'继续归档';
  const resume=node('button',target.tvdb_id?(pause?'暂停整个项目':retryResume?'重试继续项目':'继续整个项目'):resumeLabel,undefined,pause?'pause':'play');
  resume.disabled=disabled||['pending','blocked'].includes(status?.state)||(!pause&&resources.some(r=>r.disk_paused));
  resume.dataset.taskControl=target.id+':resume';
  resume.onclick=()=>action(resume,async()=>{const r=await api('task-action',{id:target.id,action:pause?'pause':'resume'});notice(downloading?r.message:'已继续归档。');await tasks();});
  const cancel=node('button',(target.tvdb_id?'取消项目':'取消')+(downloading?'下载':'归档'));cancel.disabled=disabled||['pending','blocked'].includes(status?.state)||status?.action==='cancel';cancel.onclick=()=>openTaskDialog({...target,archiveOnly:!downloading},'cancel');
  cancel.dataset.taskControl=target.id+':cancel';
  const remove=node('button',target.tvdb_id?'删除追剧项目':'删除资源','quiet danger','trash');remove.disabled=disabled||status?.state==='pending';remove.onclick=()=>openTaskDialog(target,'delete');
  remove.dataset.taskControl=target.id+':delete';
  if(status?.can_keep)box.append(keepRemaining(status.id||target.id));
  if(!downloading&&resources.length)box.append(node('span',resources.length===1?(seedStates[resources[0].state]||'下载已完成'):'下载已完成','task-seed-state muted'));
  const others=secondary||box;
  if(downloading){box.append(resume);others.append(cancel);}
  else if(retryResume||archiving){
    if(retryResume||cancelled)box.append(resume);
    else others.append(cancel);
  }
  others.append(remove);return box;
}
function openTaskDialog(target, operation){
  taskTarget={...target,operation};
  $('task-dialog-title').textContent=operation==='delete'?(target.tvdb_id?'删除整个追剧项目':'删除资源'):(target.archiveOnly?'取消归档':'取消下载');
  $('task-dialog-name').textContent=target.name;
  $('task-dialog-description').textContent=operation==='delete'?(target.tvdb_id?'停止该剧追更，移除全部相关下载与归档条目。':'移除此资源的下载与归档条目。'):(target.archiveOnly?'停止尚未发布的归档，保留本地文件和已发布的云端影片。':'终止当前下载和后续上传，保留本地文件，之后可选择继续下载。')+(target.tvdb_id?'该剧也会暂停追更。':'');
  $('task-delete-options').hidden=operation!=='delete';document.querySelector('[name=delete-files][value=false]').checked=true;
  $('confirm-task').textContent=operation==='delete'?'确认删除':target.archiveOnly?'确认取消归档':'确认取消下载';updateTaskDeleteMode();$('task-dialog-error').hidden=true;$('task-dialog').showModal();
}
function taskRequest(){
  const mode=document.querySelector('[name=delete-files]:checked').value;
  return {id:taskTarget.id,action:taskTarget.operation,delete_files:taskTarget.operation==='delete'&&mode!=='false',
    delete_all:taskTarget.operation==='delete'&&mode==='all',
    revision:taskTarget.operation==='delete'?taskTarget.revision:undefined};
}
async function updateTaskDeleteMode(){
  const request=taskRequest(), all=request.delete_all;
  const generation=++taskPreview, confirm=$('confirm-task');
  taskScope='';
  const preview=request.action==='delete';
  $('task-all-details').hidden=!preview;
  $('task-all-details').classList.toggle('entries-only',!request.delete_files);
  $('task-local-label').textContent=request.delete_files?'VPS 文件':'将移除的下载任务';
  $('task-cloud-files').hidden=!all;
  $('task-dialog-cloud-note').textContent=all?'将停止做种，删除所选范围的 VPS 文件、云端原件及已归档字幕，清理 Emby 索引并扫描。云端删除无法在此撤销；未选中的项目／资源保留。':'云端已归档影片保留。合集或资源包的操作会影响包内全部文件。';
  if(request.action==='delete')confirm.textContent=all?'确认删除所有':'确认删除';
  confirm.disabled=taskSubmitting||preview;
  $('retry-task-preview').hidden=true;
  if(!preview)return;
  $('task-preview-status').textContent='正在核对操作范围…';
  $('task-local-files').replaceChildren();
  $('task-all-files').replaceChildren();
  try {
    const result=await api('task-action',{...request,preview:true});
    if(generation!==taskPreview)return;
    if(!result.scope)throw new Error('未取得操作范围，请重新核对。');
    if(request.delete_files){
      $('task-local-files').replaceChildren(...(result.local.length ? result.local : ['没有本地文件记录']).map(v=>node('li',v)));
      $('task-all-files').replaceChildren(...(result.cloud.length ? result.cloud : ['没有已归档的云端文件']).map(v=>node('li',v)));
      $('task-preview-status').textContent='请核对以下文件。';
    }else{
      $('task-local-files').replaceChildren(...(result.resources.length?result.resources:['无下载任务']).map(v=>node('li',v)));
      $('task-preview-status').textContent=(result.monitored?'将停止追更。':'')+'将移除 '+result.job_count+' 条归档任务记录，保留本地和云端文件。';
    }
    taskScope=result.scope;
    confirm.disabled=taskSubmitting;
  } catch(error) {
    if(generation===taskPreview){
      $('task-preview-status').textContent=error.message.replace(/[。.]$/,'')+'。';
      $('retry-task-preview').hidden=false;
    }
  }
}
$('retry-task-preview').onclick=updateTaskDeleteMode;
document.querySelectorAll('[name=delete-files]').forEach(input=>input.onchange=updateTaskDeleteMode);
$('close-task-dialog').onclick=()=>$('task-dialog').close();
$('task-form').onsubmit=async event=>{
  event.preventDefault();
  const request=taskRequest(), target=taskTarget, confirm=$('confirm-task');
  if(taskSubmitting||request.action==='delete'&&!taskScope)return;
  if(request.action==='delete')request.scope=taskScope;
  taskSubmitting=confirm.disabled=true;
  $('task-dialog-error').hidden=true;
  try {
    const result=await api('task-action',request);
    if(taskTarget===target)$('task-dialog').close();
    notice(target.operation==='cancel'&&target.archiveOnly?'已申请取消归档，等待当前提交结束后核对。已发布的云端影片保留。':result.message);
    await tasks();
  } catch(error) {
    if(taskTarget!==target)return;
    $('task-dialog-error').textContent=error.message;
    $('task-dialog-error').hidden=false;
    if(error.status===409)await updateTaskDeleteMode();
  } finally {
    taskSubmitting=false;
    confirm.disabled=taskRequest().action==='delete'&&!taskScope;
  }
};
let historyVersion='', historyCursors=[''], historyNext=null, historyRequest=0;
function resetTaskView(){
  taskPreview++;
  historyRequest++;
  historyVersion='';
  historyCursors=[''];
  historyNext=null;
  $('task-history-list').replaceChildren();
  $('task-list').hidden=false;
  $('task-alert').hidden=$('task-history').hidden=$('task-discovery').hidden=$('task-summary').hidden=true;
  $('toggle-history').setAttribute('aria-expanded','false');
}
function showTaskAlert(alerts){
  const badge=$('task-alert');
  badge.hidden=!alerts?.count;
  if(badge.hidden)return;
  badge.textContent=alerts.count>99?'99+':String(alerts.count);
  const label=(alerts.local?'归档异常':'需要处理')+' '+alerts.count+' 组';
  badge.title=label+' · '+new Date(alerts.at*1000).toLocaleTimeString('zh-CN',{hour12:false});
  badge.setAttribute('aria-label',label);
}
function renderTaskFiles(parent,g,multiple,expanded){
  const linked=new Set();
  for(const t of g.resources){
    const resource=node('section',undefined,'task-resource');
    const resourceAction=g.resource_actions?.['torrent:'+t.hash];
    if(t.files_unavailable)resource.append(node('p',t.name+' · 文件清单暂不可用。','task-note'));
    if(t.disk_paused&&multiple)resource.append(node('p',(t.name||g.name)+' · 磁盘保护暂停','task-note'));
    if(resourceAction?.reconciling)resource.append(node('p','已停止删除，等待云盘核对已移除的原件。','task-note'));
    else if(resourceAction?.error&&resourceAction.state!=='pending')resource.append(node('p',actionErrors[resourceAction.error]||'操作尚未确认，请刷新后重试。','warning-text'));
    else if(resourceAction?.state==='pending')resource.append(node('p',(resourceAction.action==='delete'?'删除处理中':'取消处理中')+' · '+(actionErrors[resourceAction.error]||'正在确认任务状态'),'warning-text'));
    const byId=new Map(t.uploads.map(j=>[j.id,j]));
    for(const f of t.files.filter(f=>f.priority)){
      const job=byId.get(f.job_id);
      if(job){
        resource.append(uploadRow(job,!multiple&&!g.tvdb_id,!!g.tvdb_id));
        linked.add(job.id);
      }else if(multiple||g.tvdb_id){
        const fileStatus=t.progress<1?(f.progress>=1?'下载已完成':(qbStates[t.state]||'下载中')):(f.role==='extra'?'不自动归档':(g.tvdb_id?'等待导入':'等待上传'));
        const label=f.role==='extra'?f.name.split('/').pop():g.tvdb_id?episodeTitle(f.name):f.name;
        const fileRow=row(label,[fileStatus,(f.progress*100).toFixed(1)+'%',size(f.size)],'upload-row');
        fileRow.firstChild.firstChild.title=f.name;
        if(f.role==='extra')fileRow.classList.add('task-extra');
        resource.append(fileRow);
      }
    }
    for(const job of t.uploads.filter(j=>!linked.has(j.id))){
      resource.append(uploadRow(job,!multiple&&!g.tvdb_id,!!g.tvdb_id));
      linked.add(job.id);
    }
    if(g.tvdb_id){
      const source=node('details',undefined,'task-source');
      source.dataset.key=g.id+':'+t.hash;
      source.open=expanded.has(source.dataset.key);
      source.append(node('summary','资源详情与操作'),node('p',t.name,'row-description'));
      t.files.filter(f=>f.priority).forEach(f=>source.append(node('p',f.name,'row-description')));
      source.append(taskButtons({...t,id:'torrent:'+t.hash,tvdb_id:null},resourceAction,['pending','blocked'].includes(g.action?.state)));
      resource.append(source);
    }
    if(resource.childElementCount)parent.append(resource);
  }
  for(const job of g.uploads.filter(j=>!linked.has(j.id)))parent.append(uploadRow(job,!multiple&&!g.tvdb_id));
}
async function loadTaskDetail(detail, group, expanded){
  const body=detail.lastChild;
  if(!detail.open||body.childNodes.length)return;
  body.append(loadingNode('正在核对文件…'));
  try {
    const result=await api('tasks?scope=detail&id='+encodeURIComponent(group.id));
    if(!detail.isConnected)return;
    const current=result.items.find(g=>g.id===group.id);
    if(!current||(group.revision&&group.revision!==current.revision))throw new Error('项目已变化，请刷新任务列表。');
    body.replaceChildren();
    renderTaskFiles(body,current,true,expanded);
  }catch(error){
    const retry=node('button','重试');
    retry.onclick=()=>{body.replaceChildren();loadTaskDetail(detail,group,expanded);};
    body.replaceChildren(node('p',error.message,'task-note'),retry);
  }
}
function taskRow(g,expanded,diskFree){
  const stats=taskStats(g), downloading=g.resources.filter(t=>t.progress<1);
  const total=g.resources.reduce((n,t)=>n+(t.size||0),0);
  const speed=downloading.reduce((n,t)=>n+(t.dlspeed||0),0);
  const progress=total?g.resources.reduce((n,t)=>n+(t.size||0)*t.progress,0)/total:g.resources.length?g.resources.reduce((n,t)=>n+t.progress,0)/g.resources.length:1;
  const multiple=g.multiple||g.file_count>1||g.file_count===null||g.resources.length>1||g.lazy;
  const state=taskState(g,downloading),done=state==='已发布到云盘';
  const el=row(g.name,[g.tvdb_id?'追剧项目':'独立下载',state,g.file_count===null?'文件数未知':g.file_count+' 个文件',
    total>0?size(total):'',speed>0?size(speed)+'/s':'',stats.videos&&!done?'已发布 '+stats.videos+' 个视频':'',
    stats.checks&&multiple?stats.checks+' 个待复核':'',stats.failed&&multiple?stats.failed+' 个失败':'',
    downloading.length?'下载 '+(progress*100).toFixed(1)+'%':''],'task-row');
  el.dataset.id=g.id;
  el.dataset.section=g.section||'active';
  const body=el.firstChild;
  if(downloading.length){
    const bar=node('progress',undefined,'task-download-progress');
    bar.max=1;bar.value=progress;bar.setAttribute('aria-label','当前资源下载进度');
    body.append(bar);
  }
  const protectedCount=g.resources.filter(t=>t.disk_paused).length;
  if(protectedCount){
    body.append(node('p',protectedCount+' 个资源因磁盘空间不足自动暂停。'+(Number.isFinite(diskFree)?'当前可用 '+size(diskFree)+'。':'')+'满足下载、暂存和保留空间后，再多出 1 GiB 自动恢复。','task-note'));
  }
  if(g.resources.some(t=>t.files_unavailable)){
    const retry=node('button','重试文件清单');
    retry.dataset.taskControl=g.id+':files';
    retry.onclick=()=>action(retry,tasks);
    body.append(retry);
  }
  const resourceBusy=Object.values(g.resource_actions||{}).some(a=>['pending','blocked'].includes(a.state));
  if(resourceBusy)body.append(node('p','部分资源正在处理或等待核对，请展开查看。','task-note'));
  for(const status of Object.values(g.resource_actions||{})){
    if(status.can_keep&&!g.resources.some(t=>'torrent:'+t.hash===status.id)){
      body.append(node('p',actionErrors[status.error]||'资源删除暂未完成。','task-note'),keepRemaining(status.id));
    }
  }
  if(g.action?.reconciling||Object.values(g.resource_actions||{}).some(a=>a.reconciling)){
    body.append(node('p','已停止删除，等待云盘核对已移除的原件。','task-note'));
  }else if(g.action?.error)body.append(node('p',actionErrors[g.action.error]||'暂未完成，保留数据并自动重试。','task-note'));
  if(g.action?.state==='pending'&&g.action.action==='cancel')body.append(node('p','已申请取消，等待当前提交结束后核对。','task-note'));
  const more=node('details',undefined,'more-actions'),summary=node('summary','更多'),menu=node('div');
  const buttons=taskButtons(g,g.action,resourceBusy,menu);
  more.dataset.key=g.id+':menu';
  more.open=expanded.has(more.dataset.key);
  more.append(summary,menu);
  summary.onclick=()=>{if(!more.open)menu.classList.toggle('align-left',more.getBoundingClientRect().right<210);};
  menu.onclick=()=>{more.open=false;};
  const seed=buttons.querySelector('.task-seed-state');
  if(seed)body.querySelector('.row-meta').append(seed);
  if(done){
    const watch=node('button','去电影墙',undefined,'play');
    watch.dataset.taskControl=g.id+':watch';
    watch.onclick=()=>$('watch').click();
    buttons.prepend(watch);
  }
  buttons.append(more);
  el.append(buttons);
  if(multiple){
    const detail=node('details',undefined,'task-files');
    detail.dataset.key=g.id;
    detail.open=expanded.has(g.id);
    const content=node('div');
    detail.append(node('summary',g.file_count===null?'查看资源与操作':'查看文件（'+g.file_count+'）'),content);
    body.append(detail);
    if(g.lazy){
      detail.ontoggle=()=>loadTaskDetail(detail,g,expanded);
    }else renderTaskFiles(content,g,true,expanded);
  }else if(!done||g.tvdb_id||resourceBusy){
    const inline=node('div',undefined,'task-inline');
    renderTaskFiles(inline,g,false,expanded);
    body.append(inline);
  }
  return el;
}
function updateTaskRows(list,items,emptyText,diskFree){
  if(!items.length){
    if(list.querySelector('.empty')?.textContent!==emptyText)list.replaceChildren(node('p',emptyText,'empty','download'));
    return;
  }
  const old=new Map([...list.children].map(el=>[el.dataset.id,el]));
  const focused=list.contains(document.activeElement)?document.activeElement:null;
  const control=focused?.dataset.taskControl;
  const detailKey=focused?.matches('summary')&&focused.parentElement.dataset.key;
  const scroll=focused?.getBoundingClientRect().top;
  for(const [index,g] of items.entries()){
    const existing=old.get(g.id);
    const signature=JSON.stringify([g,g.resources.some(r=>r.disk_paused)?diskFree:null]);
    let el=existing;
    if(!el||el.taskSignature!==signature){
      const expanded=new Set([...existing?.querySelectorAll('details[open]')||[]].map(e=>e.dataset.key));
      el=taskRow(g,expanded,diskFree);
      el.taskSignature=signature;
      existing?.replaceWith(el);
    }
    if(list.children[index]!==el)list.insertBefore(el,list.children[index]||null);
    old.delete(g.id);
  }
  for(const el of old.values())el.remove();
  if(focused&&document.activeElement!==focused){
    const next=control?list.querySelector('[data-task-control="'+CSS.escape(control)+'"]'):
      detailKey?list.querySelector('details[data-key="'+CSS.escape(detailKey)+'"] > summary'):null;
    if(next){
      next.focus({preventScroll:true});
      window.scrollBy(0,next.getBoundingClientRect().top-scroll);
    }
  }
}
function taskHistoryChanged(message){
  historyRequest++;
  historyCursors=[''];
  historyNext=null;
  $('task-history-list').replaceChildren();
  $('history-page').textContent='';
  $('history-prev').disabled=$('history-next').disabled=true;
  $('history-status').textContent=message;
  $('history-status').hidden=$('history-retry').hidden=false;
}
async function loadHistory(cursors=['']){
  const revision=++historyRequest;
  $('history-prev').disabled=$('history-next').disabled=true;
  $('history-status').textContent='正在读取历史记录…';
  $('history-status').hidden=false;
  $('history-retry').hidden=true;
  try{
    const response=await api('tasks?scope=history&limit=50&cursor='+encodeURIComponent(cursors.at(-1)));
    if(revision!==historyRequest)return;
    if(cursors.length>1&&response.history_version!==historyVersion){
      taskHistoryChanged('历史记录已变化，请重新加载。');
      return;
    }
    historyVersion=response.history_version;
    historyCursors=cursors;
    historyNext=response.next_cursor;
    updateTaskRows($('task-history-list'),response.items,'还没有历史记录。');
    $('history-status').hidden=true;
    $('history-prev').disabled=cursors.length===1;
    $('history-next').disabled=!historyNext;
    $('history-page').textContent='按记录顺序 · 第 '+cursors.length+' 页，共 '+response.history_count+' 组';
  }catch(error){
    if(revision!==historyRequest)return;
    $('history-status').textContent=error.message;
    $('history-retry').hidden=false;
  }
}
function toggleHistory(open){
  $('task-history').hidden=!open;
  $('task-list').hidden=open;
  $('toggle-history').setAttribute('aria-expanded',String(open));
  $('toggle-history').textContent=open?'返回当前任务':'查看历史 '+$('toggle-history').dataset.count;
  if(open)loadHistory();
  else historyRequest++;
}
$('toggle-history').onclick=()=>toggleHistory($('task-history').hidden);
$('history-prev').onclick=()=>loadHistory(historyCursors.slice(0,-1));
$('history-next').onclick=()=>loadHistory([...historyCursors,historyNext]);
$('history-retry').onclick=()=>loadHistory();
function updateTaskSummary(response){
  if(response.history_count===undefined)return;
  const active=response.items.filter(g=>g.section==='active').length;
  const alert=response.attention_count||0, seeds=response.items.length-active-alert;
  showTaskAlert({count:alert,at:response.at});
  $('task-summary').hidden=false;
  const totals=$('task-totals');
  const summary=[alert,active,seeds].join(',');
  if(totals.dataset.summary!==summary){
    totals.replaceChildren(node(alert?'strong':'span','需要处理 '+alert),node('span','进行中 '+active),node('span','做种 '+seeds));
    totals.dataset.summary=summary;
  }
  if(historyVersion&&historyVersion!==response.history_version&&!$('task-history').hidden){
    taskHistoryChanged('历史记录有更新，返回当前任务可查看正在处理的资源。');
  }
  historyVersion=response.history_version;
  $('toggle-history').dataset.count=String(response.history_count);
  if($('task-history').hidden)$('toggle-history').textContent='查看历史 '+response.history_count;
}
async function tasks() {
  if(tasksBusy){tasksAgain=true;return;}tasksBusy=true;tasksAgain=false;
  const list=$('task-list'), refresh=$('task-refresh-status'),session=csrf;
  const hadRows=list.querySelector('.task-row,.empty')!==null;
  if(!hadRows)list.replaceChildren(loadingNode('正在读取下载与归档任务…'));
  try {
    const query=new URLSearchParams({scope:'active'});
    list.querySelectorAll('details.task-files[open]').forEach(el=>query.append('open',el.dataset.key));
    const response=await api('tasks?'+query);
    if(!session||csrf!==session)return;
    updateTaskSummary(response);
    const issue=response.discovery_issue;
    $('task-discovery').hidden=!issue;
    if(issue)$('task-discovery').textContent=issue.message+' '+issue.dest;
    updateTaskRows(list,response.items,response.history_count?'当前没有活动任务，可在历史中查看已结束的记录。':'当前没有下载或归档任务。',response.disk_free);
    refresh.textContent='当前任务更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  } catch(error) {
    if(!session||csrf!==session)return;
    if(!hadRows)list.replaceChildren();
    refresh.textContent=hadRows?'刷新失败，仍显示上次结果。':'暂时无法读取任务，请刷新重试。';
    throw error;
  } finally {tasksBusy=false;if(tasksAgain){tasksAgain=false;if(csrf&&currentView==='tasks')tasks().catch(()=>{});}}
}
$('watch').onclick=()=>{
  if (playbackServer) { location.assign(playbackServer + '/'); return; }
  const address=['127.0.0.1','localhost','[::1]'].includes(location.hostname)?location.protocol+'//'+location.hostname+':8095':location.origin;
  const openDirect=()=>{location.href=address+'/';};
  const target=window.open('about:blank','_blank');
  if(!target){notice('浏览器阻止了看片窗口，请允许本站弹出窗口，或直接前往电影墙。',true,'直接前往电影墙',openDirect);return;}
  action($('watch'),async()=>{
    const auth=api('watch-session',{});
    try {
      await new Promise((resolve,reject)=>{
        const timer=setTimeout(()=>finish(new Error('看片页面连接超时，请重试或直接前往电影墙。')),25000);
        const watcher=setInterval(()=>{if(target.closed)finish();},500);
        function finish(error){clearTimeout(timer);clearInterval(watcher);window.removeEventListener('message',receive);error?reject(error):resolve();}
        async function receive(event){
          if(event.source!==target||event.origin!==address)return;
          if(event.data?.type==='cinema-watch-ready'){
            try{target.postMessage({type:'cinema-watch-login',auth:await auth},address);}catch(e){finish(e);}
          }else if(event.data?.type==='cinema-watch-complete'){finish();target.focus();}
          else if(event.data?.type==='cinema-watch-error')finish(new Error('无法保存看片会话，请允许本站使用本地存储后重试。'));
        }
        window.addEventListener('message',receive);
        target.location=address+'/web/index.html?cinemaHandoff='+Date.now()+'#!/login?cinemaHandoff=1';
        auth.catch(finish);
      });
    }catch(e){notice(e.message,true,'直接前往电影墙',openDirect);}
  });
};
$('refresh-series').onclick = () => action($('refresh-series'), series);
$('refresh-tasks').onclick = () => action($('refresh-tasks'), async()=>{
  await tasks();
  if(!$('task-history').hidden)await loadHistory();
});
let playbacksBusy=false;
async function playbacks(){
  if(playbacksBusy)return;playbacksBusy=true;
  const list=$('playback-list'), refresh=$('playback-refresh-status');
  const hadRows=list.querySelector('.playback-row,.empty')!==null;
  if(!hadRows)list.replaceChildren(loadingNode('正在读取播放记录…'));
  try{
    const result=await api('playbacks');list.replaceChildren();
    if(!result.items.length)list.append(node('p','暂无播放记录。开始播放后会自动记录；升级前的播放和绕过影院入口的播放不在此列。','empty','history'));
    const routes={cloud:'网盘直连跳转',vps:'VPS 中转',unknown:'直连尚未确认'},states={playing:'播放中',paused:'已暂停',stopped:'已停止',inactive:'暂无近期上报',requested:'已发起请求',failed:'请求失败'};
    result.items.forEach(item=>{
      const position=formatDuration(item.position_seconds);
      const el=row(item.title,[new Date(item.started_at*1000).toLocaleString('zh-CN'),routes[item.route],states[item.state],item.client,item.device],'playback-row');
      el.classList.toggle('playback-alert',item.route==='vps'||!!item.error_status);
      el.firstChild.append(node('p',item.route==='cloud'?`HTTP ${item.http_status} → ${item.host}。视频请求已交给网盘。`:item.route==='vps'?'已观测到影院服务器返回视频数据，请检查播放链路。':item.host?`HTTP ${item.http_status} → ${item.host}，尚未确认是网盘直连。`:'尚未观测到网盘视频跳转响应。','row-description'));
      el.firstChild.append(node('p',item.has_progress?`客户端已报告播放进度 ${position}`:'尚未收到有效播放进度；跳转成功不等于客户端已成功播放。','muted'));
      if(item.error_status)el.firstChild.append(node('p',`期间出现 HTTP ${item.error_status} 错误；请检查登录、云盘连接或更换云端播放版本。`,'warning-text'));
      list.append(el);
    });
    refresh.textContent='更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  } catch(error) {
    if(!hadRows)list.replaceChildren();
    refresh.textContent=hadRows?'刷新失败，仍显示上次结果。':'暂时无法读取播放记录，请刷新重试。';
    throw error;
  } finally {playbacksBusy=false;}
}
$('refresh-playbacks').onclick=()=>action($('refresh-playbacks'),playbacks);
$('metrics-toggle').onclick=()=>{
  const open=$('metrics').classList.toggle('expanded');
  $('metrics-toggle').setAttribute('aria-expanded', String(open));
};
async function metrics() {
  if (metricsBusy || !csrf) return;
  metricsBusy = true;
  try {
    const r = await api('metrics');
    if(currentView!=='tasks')showTaskAlert(r.task_alerts);
    $('metrics-time').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', {hour12: false}) + ' · 每 10 秒刷新';
    for (const name of ['disk', 'memory']) {
      const value = r[name], meter = $(name + '-meter');
      $(name + '-label').textContent = value ? `${size(value.used)} / ${size(value.total)}` : '暂不可用';
      meter.hidden = !value;
      if (value) {
        meter.value = 100 * value.used / value.total;
        meter.classList.toggle('high', name === 'disk' && meter.value > 85);
      }
    }
    $('cpu-label').textContent = r.cpu === null ? '采样中' : `${r.cpu.toFixed(1)}%`;
    $('cpu-meter').hidden = r.cpu === null;
    if (r.cpu !== null) $('cpu-meter').value = r.cpu;
    const percent=name=>$(name+'-meter').hidden?'—':Math.round($(name+'-meter').value)+'%';
    $('metrics-toggle').textContent='磁盘 '+percent('disk')+' · 内存 '+percent('memory')+' · CPU '+percent('cpu');
    $('metrics-toggle').classList.toggle('warning-text',$('disk-meter').classList.contains('high'));
  } catch {
    $('metrics-toggle').textContent = 'VPS 状态暂不可用，点击查看';
    $('metrics-time').textContent = '状态暂不可用，稍后自动重试';
    for (const name of ['disk', 'memory', 'cpu']) {
      $(name + '-label').textContent = '暂不可用';
      $(name + '-meter').hidden = true;
    }
  } finally {
    metricsBusy = false;
  }
}
setInterval(() => { if (!document.hidden && csrf) { metrics(); if (currentView === 'tasks') tasks().catch(() => {}); if(currentView==='playbacks')playbacks().catch(()=>{}); if(currentView==='series'&&seriesPreparing)series().catch(()=>{}); } }, 10000);
window.addEventListener('focus', () => { if (csrf && currentView === 'settings') status().catch(e => notice(e.message, true)); });
(async () => {
  try {
    if (await checkFirstRun()) return;
    if (enteredWithSetupLink) showFirstRunLogin('首次设置已结束，请使用影院管理员账号登录。');
  } catch {
    if (enteredWithSetupLink) showFirstRunLogin('暂时无法确认首次设置状态，请重试或使用已有账号登录。', true);
  }
  try {
    await startPortalSession(await api('session'));
  } catch(error) {
    if(!csrf)signedIn(false);
    if(error.status!==401)notice(error.message,true);
  }
})();

$('select-season').onclick=()=>{const values=episodeItems.filter(e=>e.seasonNumber===Number($('episode-season').value)&&!e.hasFile&&!e.archived&&!e.downloading&&episodeVersionReady);const clear=values.length&&values.every(e=>selectedEpisodes.has(e.id));values.forEach(e=>clear?selectedEpisodes.delete(e.id):selectedEpisodes.add(e.id));renderEpisodes();};
