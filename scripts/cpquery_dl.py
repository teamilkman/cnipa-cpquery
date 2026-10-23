# -*- coding: utf-8 -*-
"""cpquery 登录与检索 — API下载方案的环境准备脚本

cpquery_pipeline.py 依赖本模块(get_page/search/close_dialogs/BASE),
下载本身全部走API方案(见 cpquery_pipeline.py),本脚本只做环境准备。

用法:
  python cpquery_dl.py launch                  # 启动接管用Chrome并打开cpquery
  python cpquery_dl.py login [身份]            # 导出登录二维码(身份: 自然人/法人/代理机构)
  python cpquery_dl.py search <申请号>          # 检索并点进案件详情页

Chrome路径自动探测: 环境变量 CPQUERY_CHROME > PATH > 常见安装位置。

设计要点:
  1. 必须接管真实Chrome(手动启动+remote-debugging-port),DrissionPage原生
     启动会带 webdriver 标记,被站点防护识别 -> 页面400空白。
  2. 登录走统一认证: 选身份tab -> 点扫码按钮 -> 抓base64二维码 -> 用户用
     "专利业务办理"APP扫码。SSO偶发"安全异常"页,重访cpquery主页即可,
     登录态通常已种上;登录态存于Chrome profile,不删则免登录。
  3. 首页"使用说明"弹框会挡查询,必须先点"确定"关掉,否则查询0结果。
  4. 查询按钮: class含 q-btn--st 且文本含"查询"的button
     (不要用text:查询,会匹配到页面标题)。
  5. 结果行: span.hover_active 内是申请号链接,点它新开detail标签页;
     详情页可能长期空白,拿不到时pipeline自动回退首页API上下文。
  6. 空白页(HTML约39字节, title退化成URL)用 ?t=<毫秒> 破缓存重载,
     轮询 outerHTML.length>5000 再操作;此时ele()会误报“没有找到元素”。
"""
import sys, os, time, re, json, base64, subprocess, shutil

sys.stdout.reconfigure(encoding='utf-8')

from DrissionPage import ChromiumPage, ChromiumOptions

DEBUG_PORT = 9333
PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_cpquery_profile')
BASE = 'https://cpquery.cponline.cnipa.gov.cn'


def find_chrome():
    """Chrome可执行文件探测: CPQUERY_CHROME环境变量 > PATH > 常见安装位置"""
    exe = os.environ.get('CPQUERY_CHROME')
    if exe and os.path.exists(exe):
        return exe
    for name in ('chrome', 'google-chrome', 'google-chrome-stable'):
        p = shutil.which(name)
        if p:
            return p
    for c in (r'C:\Program Files\Google\Chrome\Application\chrome.exe',
              r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
              '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
              '/usr/bin/google-chrome', '/usr/bin/chromium',
              '/usr/bin/chromium-browser'):
        if os.path.exists(c):
            return c
    return None


def get_page():
    co = ChromiumOptions()
    co.set_address(f'127.0.0.1:{DEBUG_PORT}')
    return ChromiumPage(co)


def launch():
    exe = find_chrome()
    if not exe:
        print('未找到Chrome: 设环境变量 CPQUERY_CHROME 指向chrome可执行文件后重试')
        return
    subprocess.Popen([
        exe,
        f'--remote-debugging-port={DEBUG_PORT}',
        f'--user-data-dir={PROFILE_DIR}',
        '--no-first-run', '--no-default-browser-check', '--start-maximized',
        f'{BASE}/chinesepatent/index',
    ], close_fds=True)
    print('Chrome已启动, 等待页面...')
    time.sleep(8)
    p = get_page()
    print('标签页:', [t.url[:80] for t in p.get_tabs()])


def close_dialogs(tab):
    """关闭使用说明等弹框"""
    for btn_text in ('确 定', '确定'):
        for e in tab.eles(f'xpath://button[contains(., "{btn_text}")]'):
            try:
                e.click(by_js=True)
                time.sleep(0.5)
                break
            except Exception:
                pass


def qr_login(role='自然人'):
    p = get_page()
    tab = p.latest_tab
    tab.get(f'{BASE}/chinesepatent/index')
    time.sleep(6)
    url = tab.url
    if 'tysf' not in url:
        print('未跳到登录页,当前URL:', url)
        print('若已在详情系统内,无需登录')
        return
    label = role if role.endswith('登录') else f'{role}登录'
    hit = False
    for e in tab.eles('xpath://label[contains(@class,"title-item-btn")]'):
        if (e.text or '').strip() == label:
            e.click()
            time.sleep(1.5)
            hit = True
            break
    if not hit:
        labels = [(e.text or '').strip()
                  for e in tab.eles('xpath://label[contains(@class,"title-item-btn")]')]
        print(f'未找到身份tab "{label}", 可选: {labels}')
        return
    # 点扫码按钮
    for e in tab.eles('xpath://button[contains(@class,"qrImg")]'):
        try:
            e.click()
            time.sleep(2)
            break
        except Exception:
            continue
    # 抓base64二维码
    qr = tab.ele('xpath://img[contains(@src,"base64")]', timeout=5)
    if not qr:
        print('未找到二维码图片')
        return
    data = base64.b64decode(qr.attr('src').split(',', 1)[1])
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'qr_login.png')
    with open(out, 'wb') as f:
        f.write(data)
    print('二维码已保存:', out)
    print('请用专利业务办理APP扫码,完成后运行search继续')


SEL_INPUT = 'xpath://input[@placeholder="例如: 2010101995057"]'
SEL_QUERY = 'xpath://button[contains(@class,"q-btn--st") and contains(.,"查询")]'

# 旁路校验:直接调搜索接口,区分“接口被拦截(空体)”与“号码不存在”。
# 前端收到空体时会渲染成“共查询到 0 条”,与真的无结果无法从界面区分。
PUBLIC_SEARCH_JS = r"""
const token = localStorage.getItem('ACCESS_TOKEN');
const userType = localStorage.getItem('USER_TYPE') || 'USER_RZ_ZIRANREN';
return fetch('/api/search/undomestic/publicSearch', {
  method: 'POST',
  headers: {'Authorization': 'Bearer ' + token, 'userType': userType,
            'Content-Type': 'application/json;charset=UTF-8'},
  body: JSON.stringify({zhuanlilx: '', page: 1, size: 10, zhuanlisqh: arguments[0],
                        sortDataName: '', sortType: ''})
}).then(r => r.text());
"""


def page_html_len(tab):
    """页面真实HTML长度。防护会返回约39字节的空白文档,此时任何ele()都报找不到元素。"""
    try:
        return int(tab.run_js('return (document.documentElement.outerHTML||"").length') or 0)
    except Exception:
        return 0


def wait_ready(tab, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        if page_html_len(tab) > 5000:
            return True
        time.sleep(1)
    return False


def usable_index_tab(p, tries=8):
    """取可用的首页tab:按“页面可用”判断(有搜索框且HTML达标),不按URL或顺序——
    多次操作后常堆积多个同URL的空白tab,latest_tab往往正是坏的那个。
    空白页用 ?t=<毫秒> 破缓存重载。"""
    for i in range(tries):
        try:
            cands = [t for t in p.get_tabs()
                     if 'chinesepatent' in (t.url or '') and '/detail/' not in (t.url or '')]
        except Exception:
            cands = []
        for t in cands:
            try:
                if page_html_len(t) > 5000 and t.ele(SEL_INPUT, timeout=1):
                    return t
            except Exception:
                continue
        tab = cands[0] if cands else p.latest_tab
        try:
            tab.get(f'{BASE}/chinesepatent/index?t={int(time.time()*1000)}', timeout=40)
        except Exception as ex:
            print('   导航异常:', str(ex)[:60])
        wait_ready(tab, 15)
        time.sleep(2)
        print(f'   首页空白/未就绪, 重载 {i+1}/{tries}')
    return None


def public_search_count(tab, pat, tries=10):
    """返回 (total, 名称); total=None 表示接口持续被拦,不可据此判定案件不存在。"""
    for _ in range(tries):
        try:
            r = tab.run_js(PUBLIC_SEARCH_JS, pat, timeout=60)
        except Exception:
            r = None
        if r and len(r.strip()) > 6:
            try:
                d = json.loads(r)
                if d.get('code') == 200:
                    data = d.get('data') or {}
                    recs = data.get('records') or [{}]
                    return data.get('total', 0), (recs[0].get('zhuanlimc') or '').strip()
            except Exception:
                pass
        time.sleep(5)
    return None, ''


def search(apply_no):
    """检索并点进详情页。查询按钮可重复触发:搜索接口被拦截时前端渲染“0条”,
    实测连续第6次才出结果。返回False时调用方可回退首页API上下文。"""
    p = get_page()
    tab = usable_index_tab(p)
    if tab is None:
        print('首页不可用(空白页/未登录): 请重跑 launch/login')
        return False
    close_dialogs(tab)
    n = 0
    for attempt in range(1, 15):
        try:
            inp = tab.ele(SEL_INPUT, timeout=5)
            btn = tab.ele(SEL_QUERY, timeout=5)
            if not inp or not btn:
                raise RuntimeError('查询控件缺失')
            inp.clear()
            inp.input(apply_no)
            time.sleep(0.4)
            close_dialogs(tab)
            btn.click()
        except Exception as ex:
            print(f'  第{attempt}次查询异常: {str(ex)[:60]}')
            tab = usable_index_tab(p, tries=3) or tab
            close_dialogs(tab)
            continue
        time.sleep(4 if attempt == 1 else 7)
        body = tab.ele('tag:body').text or ''
        m = re.search(r'共查询到\s*(\d+)\s*条', body)
        n = int(m.group(1)) if m else 0
        if n > 0:
            print(f'结果数: {n} (第{attempt}次查询)')
            break
        print(f'  第{attempt}次查询: 0条(疑似搜索接口空响应), 重试')
        if attempt % 4 == 0:
            tab = usable_index_tab(p) or tab
            close_dialogs(tab)
    if n == 0:
        total, name = public_search_count(tab, apply_no, tries=3)
        if total is None:
            print('连续0条且搜索接口持续被拦: 检查登录态或稍后重试')
        elif total == 0:
            print('publicSearch 旁路确认: 该申请号不存在')
        else:
            print(f'publicSearch 旁路有 {total} 条({name}),前端未渲染——将用首页API上下文继续')
        return False
    link = tab.ele(f'xpath://span[contains(@class,"hover_active") and text()="{apply_no}"]', timeout=10)
    if not link:
        print(f'未找到结果行链接: {apply_no}')
        return False
    link.click()
    end = time.time() + 30
    while time.time() < end:
        time.sleep(1)
        try:
            tabs = p.get_tabs()
        except Exception:
            tabs = []
        for t in tabs:
            if '/detail/' not in (t.url or ''):
                continue
            for i in range(10):
                try:
                    if apply_no in (t.ele('tag:body').text or ''):
                        print('详情页:', t.url[:90])
                        return True
                    # 空白文档(HTML仅约39字节)不会自行恢复,不必等满10秒
                    if i >= 4 and page_html_len(t) < 5000:
                        break
                except Exception:
                    pass
                time.sleep(1)
            print('详情页已打开但正文未含申请号:', t.url[:90])
            return False
    print('未打开详情页(可回退首页API上下文)')
    return False


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == 'launch':
        launch()
    elif cmd == 'login':
        qr_login(sys.argv[2] if len(sys.argv) > 2 else '自然人')
    elif cmd == 'search':
        search(sys.argv[2])
    else:
        print(__doc__)


if __name__ == '__main__':
    main()
