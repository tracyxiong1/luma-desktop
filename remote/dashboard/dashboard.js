const token = location.hash.slice(1);
history.replaceState(null, '', location.pathname);
const notice = document.querySelector('#notice');
const container = document.querySelector('#desktops');
const labels = {idle: '空闲', busy: '使用中', draining: '正在交还', blocked: '已阻止',
    recovering: '恢复中', ended: '已结束', locked: '已锁定'};
const reasons = {login: '登录', approval: '确认授权', decision: '选择下一步', other: '人工协助'};
let loading = false;

async function request(path, body) {
    const response = await fetch(path, {method: 'POST', cache: 'no-store', credentials: 'omit',
        headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + token},
        body: JSON.stringify(body)});
    if (!response.ok) throw new Error('unavailable');
    return response.json();
}

async function openDesktop({name, generation}) {
    const page = window.open('about:blank', '_blank');
    if (!page) {
        notice.textContent = '请允许此页面打开新标签页。';
        return;
    }
    page.opener = null;
    try {
        const {url} = await request('/open', {name, generation});
        page.location.replace(url);
    } catch {
        page.close();
        notice.textContent = '桌面已变更，请刷新后重新选择。';
    }
}

function update(row) {
    let card = document.getElementById('desk-' + row.name);
    if (!card) {
        card = document.querySelector('template').content.firstElementChild.cloneNode(true);
        card.id = 'desk-' + row.name;
        card.querySelector('h2').textContent = row.name;
        container.append(card);
    }
    const state = row.locked ? 'locked' : row.state;
    card.dataset.state = state;
    card.querySelector('.state').textContent = labels[state] || '暂不可用';
    card.querySelector('.details').textContent = [row.generation, row.port && '端口 ' + row.port,
        row.browser && '独立浏览器', row.documents && '可读取文档'].filter(Boolean).join(' · ');
    const attention = card.querySelector('.attention');
    attention.hidden = !row.assistance;
    const action = row.original_host ? '请从原窗口接手' : '需要接手';
    attention.textContent = row.assistance ? action + ' · ' + (reasons[row.assistance] || '人工协助') : '';
    const button = card.querySelector('button');
    button.disabled = !['busy', 'idle', 'draining'].includes(row.state);
    button.onclick = () => openDesktop(row);
}

async function refresh() {
    if (loading) return;
    loading = true;
    try {
        const rows = await request('/list', {});
        for (const card of [...container.children]) {
            if (!rows.some(row => card.id === 'desk-' + row.name)) card.remove();
        }
        rows.forEach(update);
        const live = rows.filter(row => row.state === 'busy' || row.state === 'idle').length;
        notice.textContent = rows.length ? live + ' 个桌面在线' : '暂无托管桌面。使用 luma agent start 创建桌面。';
    } catch {
        container.replaceChildren();
        notice.textContent = '无法读取桌面，请用当前管理入口重新打开。';
    } finally {
        loading = false;
    }
}

document.querySelector('#refresh').onclick = refresh;
refresh();
setInterval(() => { if (!document.hidden && token) refresh(); }, 3000);
