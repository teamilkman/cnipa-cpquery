# -*- coding: utf-8 -*-
"""cpquery 专利审查档案下载流水线 — API请求方案(页面内fetch并发,无点击)

在接管Chrome的页面上下文内(首页或详情页均可,实测等效)直接 fetch 系统API:
瑞数防护由浏览器自身的hook自动附加动态参数,无需任何点击/滚动。单份文档0.1-2秒。

用法:
  python cpquery_pipeline.py <申请号[,申请号2...]> <输出根目录>          # 全量下载
  python cpquery_pipeline.py <申请号> <根目录> --only oa,claims        # 按类型缩小
  python cpquery_pipeline.py <申请号> <根目录> --skip-existing         # 只补缺失(可重入)
         可选类型: oa(审查意见/驳回通知) claims(权利要求书) decision(无效/决定书)

流程(每案件):
  1. search() 打开detail页;详情页不可用(空白/超时)时回退首页API上下文,
     用 publicSearch 确认案件存在后继续
  2. 清单API拿各文件条目的 rid/ds/wenjiandm(见 MENU_EPS)
  3. 每条目: fetch-file-infos 拿签名页清单 -> 并发 fetch-file 取页
     (base64回传Python侧落盘)

输出: 每份文书合并为单个PDF `{out_base}_N页.pdf`;有日期的文书文件名以日期开头
  - PNG图片流: img2pdf无损嵌入A4(210x297mm,不重编码)
  - 整份即PDF的文书(决定书等): 直通写盘
  运行依赖: DrissionPage + img2pdf + pypdf(数直通PDF真实页数)
  uv run --with DrissionPage --with img2pdf --with pypdf python cpquery_pipeline.py ...

依赖: 同目录 cpquery_dl.py 的 get_page/search/close_dialogs;
已通过 qr_login 登录的接管Chrome(9333端口)。
"""
import sys, os, time, json, base64, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding='utf-8')

from cpquery_dl import (get_page, search, close_dialogs,
                        usable_index_tab, public_search_count)

# 910501: 系统侧无该文件(LOAD_FILE微服务异常),重试结果恒定,与瞬时拦截区分。
# 作为哨兵返回给调用方,报告时单列,不计入“可重试失败”。
class _Unavailable:
    def __repr__(self):
        return '系统无文件(910501)'

UNAVAILABLE = _Unavailable()

# 页面内POST任意清单API。响应一律先text()再解析:瑞数偶发拦截密集请求
# 返回HTML,直接.json()会在JS里抛异常。
API_POST_JS = r"""
const api = arguments[0];
const bodyObj = JSON.parse(arguments[1]);
const token = localStorage.getItem('ACCESS_TOKEN');
const userType = localStorage.getItem('USER_TYPE') || 'USER_RZ_ZIRANREN';
return fetch(api, {
  method: 'POST',
  headers: {
    'Authorization': 'Bearer ' + token,
    'userType': userType,
    'Content-Type': 'application/json;charset=UTF-8'
  },
  body: JSON.stringify(bodyObj)
}).then(r => r.text());
"""

# 页面内下载一份文档:页清单API(endpoint由参数传入,案卷/决定书共用)
# -> 并发取全部页,base64打包回传。
# 坑1: fetch-file 的URL必须手动拼接——URLSearchParams会把 / 编码为%2F,
#      导致部分页(尤其isDN=true首页)404。
# 坑2: 清单声明的 wenjianhzm 不可信(无效决定书清单写PNG实为PDF),
#      按魔数分流: PNG流合并进PDF, 整份PDF直通。
FETCH_DOC_JS = r"""
const run = async () => {
const infosEp = arguments[0];
const body = JSON.parse(arguments[1]);
const token = localStorage.getItem('ACCESS_TOKEN');
const userType = localStorage.getItem('USER_TYPE') || 'USER_RZ_ZIRANREN';
const headers = {'Authorization': 'Bearer ' + token, 'userType': userType, 'Content-Type': 'application/json;charset=UTF-8'};
const text = await fetch(infosEp, {method: 'POST', headers: headers, body: JSON.stringify(body)}).then(r => r.text());
let infos;
try { infos = JSON.parse(text); } catch (e) { return JSON.stringify({_raw: text.slice(0, 300), empty: !text.trim()}); }
if (infos.code !== 200) return JSON.stringify(infos);
const list = infos.data.ossLujingList || [];
const hzm = infos.data.wenjianhzm || 'PNG';
const ds = infos.data.ds;
const wjdm = infos.data.wenjiandm;
const b64 = (buf) => {
  const bytes = new Uint8Array(buf);
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
};
const results = await Promise.all(list.map(async (it) => {
  const url = '/api/pcshoss/view/fetch-file?osslujing=' + it.osslujing
    + '&wenjianhzm=' + hzm + '&timestamp=' + it.timestamp + '&sign=' + it.sign
    + '&isDN=' + it.isDN + '&ds=' + ds + '&wenjiandm=' + wjdm;
  const resp = await fetch(url);
  if (!resp.ok) return {page: it.osslujing, err: resp.status};
  const buf = await resp.arrayBuffer();
  return {page: it.osslujing, data: b64(buf)};
}));
return JSON.stringify(results);
};
return run();
"""

MENU_EPS = {
    'tzs': '/api/view/gn/scxx/tzs',
    'zjwj': '/api/view/gn/scxx/zjwj',
    'sqwj': '/api/view/gn/scxx/sqwj',
    'wxwj': '/api/view/gn/scxx/wxwj',
    'wxscjd': '/api/view/gn/scjd/wxxxwj',
    'fsscjd': '/api/view/gn/scjd/fsxxwj',
}

# 可选筛选(--only):按名称关键词缩小抓取范围。默认全量——案件类型多样
# (驳回/复审/分案各有不同文书),关键词白名单维护不过来且会漏(如驳回通知书),
# 而全量的代价只是1.3-1.5倍时间。全量最坏结果是多了没用的文件,
# 筛选最坏结果是档案不完整且用户不知道。
ONLY_PATTERNS = {
    'oa': ('审查意见通知书', '驳回'),
    'claims': ('权利要求书',),
    'decision': ('无效', '决定'),
}


def api_post(tab, endpoint, body):
    r = tab.run_js(API_POST_JS, endpoint, json.dumps(body))
    if r is None:
        return None
    try:
        return json.loads(r)
    except Exception:
        return {'_raw': str(r)[:300]}


def menu_api(tab, endpoint, body, tries=12, wait=5):
    """清单API带重试。拦截/异常响应(HTML、非200、空体)重试,与download_doc_fast
    同纪律: sleep 5即过。合法空列表(code=200且data=[])不重试——
    无无效程序的专利菜单本来就可能为空。静默吞掉错误会让整类文书缺失
    (实测: sqwj被拦截时若无重试,'申请文件0条'整个类别被跳过)。"""
    for attempt in range(tries):
        r = api_post(tab, endpoint, body)
        if isinstance(r, dict) and r.get('code') == 200:
            return r
        print(f'     !! 清单API异常(第{attempt+1}/{tries}次): {str(r)[:100]}')
        time.sleep(wait)
    return None  # 重试用尽:调用方按"清单获取失败"处理,勿当空列表


def _pillow_pdf_fallback(png_blobs):
    """img2pdf不可用/alpha通道PNG时的兜底合并(有损JPEG,仅异常路径)"""
    import io
    from PIL import Image
    imgs = []
    for raw in png_blobs:
        im = Image.open(io.BytesIO(raw))
        if im.mode in ('RGBA', 'LA', 'P'):
            bg = Image.new('RGB', im.size, (255, 255, 255))
            im = im.convert('RGBA')
            bg.paste(im, mask=im.split()[-1])
            imgs.append(bg)
        else:
            imgs.append(im.convert('RGB'))
    buf = io.BytesIO()
    imgs[0].save(buf, 'PDF', save_all=True, append_images=imgs[1:], resolution=150)
    return buf.getvalue()


def save_pages(pages, out_base):
    """pages: [{page,data}|{page,err}] -> 合并为单个PDF `{out_base}_N页.pdf`。
    返回保存的页名列表(空列表=无可存页,不产生文件)。
    - PNG图片流:img2pdf无损嵌入(A4适配,不重编码)
    - 整份即PDF的文书(决定书等):直接写
    """
    import glob as _glob
    png_blobs, pdf_blob, saved = [], None, []
    for pg in pages:
        if 'err' in pg:
            print(f'     !! 页错误 {pg["page"].split("/")[-1]}: {pg["err"]}')
            continue
        raw = base64.b64decode(pg['data'])
        if raw[:4] == b'%PDF':
            pdf_blob = raw
        else:
            png_blobs.append(raw)
        saved.append(os.path.splitext(pg['page'].split('/')[-1])[0])
    if not saved:
        return []
    os.makedirs(os.path.dirname(out_base) or '.', exist_ok=True)
    # 重试后页数可能变化:先清同base旧PDF,避免_3页/_4页并存
    for old in _glob.glob(out_base + '_*页.pdf'):
        try:
            os.remove(old)
        except OSError:
            pass
    if pdf_blob and not png_blobs:
        data = pdf_blob
        # 直通PDF的页数须取其内部真实页数(清单只算1条,决定书实为多页);
        # 对象流已压缩,正则数不出,用pypdf解析。缺pypdf时退回条目数。
        try:
            import io
            from pypdf import PdfReader
            n = len(PdfReader(io.BytesIO(pdf_blob)).pages)
        except Exception:
            n = len(saved)
    else:
        n = len(saved)
    out_pdf = f'{out_base}_{n}页.pdf'
    if pdf_blob and not png_blobs:
        pass  # data已在上面直通
    else:
        try:
            import img2pdf
            layout = img2pdf.get_layout_fun((img2pdf.mm_to_pt(210), img2pdf.mm_to_pt(297)))
            data = img2pdf.convert(png_blobs, layout_fun=layout)
        except Exception:
            data = _pillow_pdf_fallback(png_blobs)
        if pdf_blob:  # PNG与PDF混排(系统未出现过):另存防丢数据
            with open(out_base + '_原文档.pdf', 'wb') as f:
                f.write(pdf_blob)
    with open(out_pdf, 'wb') as f:
        f.write(data)
    return saved


def download_doc_fast(tab, pat, rid, ds, wjdm, out_base, anjianbh=''):
    """请求方案下载一份文档,合并为 `{out_base}_N页.pdf`;异常/缺页自动重试"""
    infos_ep = '/api/view/gn/fetch-scjd-file-infos' if anjianbh else '/api/view/gn/fetch-file-infos'
    body = {'zhuanlisqh': pat, 'rid': rid, 'ds': ds, 'wenjiandm': wjdm}
    if anjianbh:
        body['anjianbh'] = anjianbh
    for attempt in range(5):
        try:
            # 页内取页有并发+重试,必须放宽run_js默认30秒超时,否则长文档被误判失败
            r = tab.run_js(FETCH_DOC_JS, infos_ep, json.dumps(body), timeout=600)
        except Exception as ex:
            print(f'     !! JS异常(瑞数拦截?): {str(ex)[:120]}')
            time.sleep(3)
            continue
        if r is None:
            print('     !! 无响应')
            time.sleep(3)
            continue
        try:
            pages = json.loads(r)
        except Exception:
            print(f'     !! 非JSON响应: {str(r)[:200]}')
            time.sleep(3)
            continue
        if isinstance(pages, dict):
            # 910501是系统侧确无该文件,重试结果恒定——单独归类,勿当瞬时拦截空转
            if pages.get('code') == 910501:
                print('     !! 910501 系统无文件(LOAD_FILE微服务异常),重试无意义')
                return UNAVAILABLE
            # {_raw: html} 或 {code: xxx} 类错误对象。
            # 空体响应(empty:true,形如'\r\n\r\n\r\n')与HTML拦截不同:实测同参数
            # 隔段时间重发即可成功,属瞬时拦截——多等几秒。
            if pages.get('empty'):
                print('     !! 空响应体(瞬时拦截),7秒后重试')
                time.sleep(7)
            else:
                print(f'     !! 接口异常响应: {str(pages)[:150]}')
                time.sleep(3)
            continue
        errs = [pg for pg in pages if 'err' in pg]
        if not errs or attempt == 4:
            saved = save_pages(pages, out_base)
            if errs:
                print(f'     !! 仍缺页: {[pg["page"].split("/")[-1] for pg in errs]}')
            return saved
        time.sleep(2)  # 有错误页:签名可能过期,重取清单重试
    print('     !! 重试用尽仍失败——瞬时拦截未消,档案不完整,须重跑本案件此文档')
    return []


def safe(s):
    return re.sub(r'[\\/:*?"<>|]+', '_', s).strip()


def format_output_stem(prefix, name):
    """将带日期的文书整理为“日期_类型_名称”，无日期时保留原结构。"""
    match = re.match(r'^(\d{4}-\d{2}-\d{2})\s+(.+?)\s*$', name)
    if match:
        date, title = match.groups()
        return f'{date}_{prefix}_{title.strip()}'
    return f'{prefix}_{name}'


def compute_check_digit(num12):
    """中国申请号校验位:12位本体按权重2-9,2-5加权求和 mod 11(10→X)。"""
    s = sum(int(d) * w for d, w in zip(num12, [2, 3, 4, 5, 6, 7, 8, 9, 2, 3, 4, 5]))
    r = s % 11
    return 'X' if r == 10 else str(r)


def normalize_pat_no(pat_raw):
    """规范化为13位无点格式:去字母前缀(CN/ZL等)/点号;12位时补算校验位。
    用户常给授权公告号(ZL前缀)、带点申请号、带CN前缀申请号、
    或缺校验位的12位形式这类输入。
    剥任意前导字母而非枚举CN/ZL——申请号本体永以数字开头,枚举会漏新前缀;
    按位数精确匹配则漏CN+12位(缺校验位)形式。"""
    pat = pat_raw.strip().upper().replace('.', '')
    pat = re.sub(r'^[A-Z]+', '', pat)
    if re.fullmatch(r'\d{12}', pat):
        pat += compute_check_digit(pat)
    return pat


def search_with_retry(pat, tries=2):
    """search内部已连续触发查询14次(搜索接口被拦时前端渲染0条);这里再给2轮,
    每轮前重载首页以换一套防护参数。"""
    for i in range(tries):
        if search(pat):
            return True
        print(f'  检索未出详情页(第{i+1}轮), 重载首页后重试...')
        tab = usable_index_tab(get_page())
        if tab is not None:
            close_dialogs(tab)
    return False


def open_case_context(p, pat):
    """返回可用的API上下文tab:优先详情页并校验正文含申请号(防缓存上案件树数据);
    详情页拿不到(空白/超时)时回退首页,用publicSearch确认案件存在后继续。"""
    try:
        tabs = [t for t in p.get_tabs() if '/detail/' in (t.url or '')]
    except Exception:
        tabs = []
    if tabs:
        tab = tabs[-1]
        try:
            tab.refresh()
            time.sleep(6)
            close_dialogs(tab)
            shown = tab.run_js(
                'return document.body.innerText.includes(arguments[0]) ? arguments[0] : "";',
                pat) or ''
            if shown:
                print('申请号校验通过(详情页)')
                return tab
            print(f'!! 详情页正文不含 {pat}(可能是上案件缓存或空白页)')
        except Exception as ex:
            print('!! 详情页异常:', str(ex)[:80])
        for t in tabs:
            try:
                t.close()
            except Exception:
                pass
    print('回退首页API上下文(详情页不可用)')
    tab = usable_index_tab(p)
    if tab is None:
        print('!! 首页也不可用: 检查登录态或重跑 launch/login')
        return None
    total, name = public_search_count(tab, pat, tries=10)
    if total is None:
        print('!! publicSearch 持续被拦截,无法确认案件')
        return None
    if not total:
        print('!! publicSearch 确认: 该申请号不存在')
        return None
    print(f'首页上下文校验通过: {name or pat}')
    return tab


def run_case(pat_raw, root, only_keys=None, skip_existing=False):
    # 统一规范化为13位无点格式:去CN前缀/点号;12位缺校验位时自动补算
    pat = normalize_pat_no(pat_raw)
    print(f'========== {pat} ==========')
    p = get_page()
    # 先清掉所有旧detail标签:防止search新开的页与旧案件页混淆
    for t in [t for t in p.get_tabs() if '/detail/' in (t.url or '')]:
        try:
            t.close()
        except Exception:
            pass
    time.sleep(1)
    if not search_with_retry(pat):
        print('检索未出详情页, 尝试首页API上下文...')
    tab = open_case_context(p, pat)
    if tab is None:
        return

    case_dir = os.path.join(root, pat)
    os.makedirs(case_dir, exist_ok=True)
    dl_log = []
    unavailable = []
    stem_counts = {}

    def out_base_for(prefix, name):
        """同一菜单内同名条目按出现顺序命名: 名称、名称_2、名称_3…,
        与磁盘已有文件一一对应,便于 --skip-existing 精确判断而不产生副本。"""
        stem = safe(format_output_stem(prefix, name))
        k = stem_counts.get(stem, 0) + 1
        stem_counts[stem] = k
        return os.path.join(case_dir, stem if k == 1 else f'{stem}_{k}')

    def already_done(base):
        """已有对应PDF。页数会因重试变化,故按 `前缀_数字页.pdf` 匹配,
        但不匹配 `前缀_2_3页.pdf`(那是同名第2条)。"""
        import glob as _glob
        d, stem = os.path.split(base)
        pat_re = re.compile(r'^' + re.escape(stem) + r'_\d+页\.pdf$')
        return any(pat_re.match(os.path.basename(f))
                   for f in _glob.glob(os.path.join(d, '*.pdf')))

    def dl_all(items, prefix, flt=None):
        for it in items:
            ad = it.get('additionalData') or {}
            name = (it.get('name') or '').strip()
            if flt and not flt(name):
                continue
            rid, ds, wjdm = ad.get('rid'), ad.get('ds'), ad.get('wenjiandm')
            if not (rid and ds and wjdm):
                continue  # 无rid的父节点(如无效案号)跳过
            out_base = out_base_for(prefix, name)
            if skip_existing and already_done(out_base):
                print(f'  = [{prefix}] {name}: 已有,跳过')
                continue
            t0 = time.time()
            saved = download_doc_fast(tab, pat, rid, ds, wjdm, out_base)
            if saved is UNAVAILABLE:
                print(f'  ! [{prefix}] {name}: 系统无文件(910501)')
                unavailable.append((prefix, name))
            elif saved:
                print(f'  [{prefix}] {name}: {len(saved)}页 ({time.time()-t0:.1f}s)')
                dl_log.append((prefix, name, len(saved)))
            else:
                print(f'  [{prefix}] {name}: !! 下载失败(重试用尽)——档案不完整,须重跑')

    # 通知书/中间文件/申请文件(默认全量;--only时按关键词组筛选)
    only_pats = None
    if only_keys:
        only_pats = [p for k in only_keys for p in ONLY_PATTERNS.get(k, ())]

    def name_flt(name):
        if not only_pats:
            return True
        return any(p in name for p in only_pats)

    for key, prefix in [('tzs', '通知书'), ('zjwj', '中间文件'), ('sqwj', '申请文件')]:
        r = menu_api(tab, MENU_EPS[key],
                     {'zhuanlisqh': pat, 'nodeId': f'aj_gk_scxx_{key}', 'anjianbh': ''})
        if r is None:
            print(f'!! {prefix}清单获取失败(重试后仍被拦截),该类未下载——档案不完整,须重跑本案件')
            continue
        items = r.get('data') or []
        print(f'{prefix} {len(items)}条')
        dl_all(items, prefix, name_flt)

    # 无效程序案卷:wxwj列案号 -> 每案号下三个子菜单
    wx = menu_api(tab, MENU_EPS['wxwj'],
                  {'zhuanlisqh': pat, 'nodeId': 'aj_gk_scxx_wxwj', 'anjianbh': ''})
    if wx is None:
        print('!! 无效文件清单获取失败,该类未下载——档案不完整,须重跑本案件')
        wx = {'data': []}
    for case in wx.get('data') or []:
        anjian = case.get('nodeId')
        print(f'  无效案件: {anjian}')
        for sub in ['sqwj', 'zjwj', 'tzs']:
            r = menu_api(tab, f'/api/view/gn/scxx/wxwj/ajbh/{sub}',
                         {'zhuanlisqh': pat, 'nodeId': f'aj_gk_scxx_wxwj_{sub}',
                         'anjianbh': '', 'parentNodeId': anjian})
            items = (r.get('data') if r else None) or []
            if r is None:
                print(f'    {anjian}/{sub}: 清单获取失败,跳过')
            else:
                print(f'    {anjian}/{sub}: {len(items)}条')
            dl_all(items, f'无效文件_{anjian}_{sub}')

    # 无效审查决定:列表给案号 -> tzsInfo换rid -> 决定书专用页清单接口
    for key, prefix in [('wxscjd', '无效审查决定'), ('fsscjd', '复审审查决定')]:
        r = menu_api(tab, MENU_EPS[key],
                     {'zhuanlisqh': pat, 'nodeId': 'aj_gk_scjd_wxxx' if key == 'wxscjd' else 'aj_gk_scjd_fsxx',
                      'anjianbh': ''})
        if r is None:
            print(f'!! {prefix}清单获取失败,该类未下载——档案不完整,须重跑本案件')
            continue
        items = r.get('data') or []
        print(f'{prefix} {len(items)}条')
        for it in items:
            anjian = it.get('nodeId')
            name = (it.get('name') or anjian).strip()
            info = menu_api(tab, '/api/view/gn/scjd/tzsInfo',
                            {'zhuanlisqh': pat, 'nodeId': anjian, 'anjianbh': ''})
            d = (info.get('data') if info else None) or {}
            d = d if isinstance(d, dict) else {}
            if not d.get('rid'):
                print(f'  [{prefix}] {name}: 无rid,跳过')
                continue
            out_base = out_base_for(prefix, name)
            if skip_existing and already_done(out_base):
                print(f'  = [{prefix}] {name}: 已有,跳过')
                continue
            saved = download_doc_fast(tab, pat, d['rid'], d.get('ds', 'SCJD_TZS'),
                                      d.get('wenjiandm', '100000'), out_base,
                                      anjianbh=anjian)
            if saved is UNAVAILABLE:
                print(f'  ! [{prefix}] {name}: 系统无文件(910501)')
                unavailable.append((prefix, name))
            elif saved:
                print(f'  [{prefix}] {name}: {len(saved)}页')
                dl_log.append((prefix, name, len(saved)))
            else:
                print(f'  [{prefix}] {name}: !! 下载失败(重试用尽)——决定书是否未公开须人工确认')

    print(f'---- {pat} 完成: {len(dl_log)}份 ----')
    if unavailable:
        print(f'     系统无文件(910501) {len(unavailable)} 条(重试无意义,报告中单列):')
        for prefix, name in unavailable:
            print(f'       [{prefix}] {name}')


def main():
    raw = sys.argv[1:]
    only_keys, skip_existing, positional = None, False, []
    i = 0
    while i < len(raw):
        a = raw[i]
        if a == '--skip-existing':
            skip_existing = True
        elif a == '--only':
            if i + 1 < len(raw):
                only_keys = [k.strip() for k in raw[i + 1].split(',') if k.strip()]
                i += 1
        elif a.startswith('--only='):
            only_keys = [k.strip() for k in a.split('=', 1)[1].split(',') if k.strip()]
        else:
            positional.append(a)
        i += 1
    if len(positional) < 2:
        print(__doc__)
        print('用法: cpquery_pipeline.py <申请号,...> <输出根目录> [--only oa,claims,decision] [--skip-existing]')
        return
    root = positional[-1]
    os.makedirs(root, exist_ok=True)
    for pat in positional[0].split(','):
        try:
            run_case(pat, root, only_keys, skip_existing)
        except Exception as ex:
            print(f'!! {pat} 异常: {ex}')


if __name__ == '__main__':
    main()
