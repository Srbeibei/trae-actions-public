#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CORR-FINALIZE-PUSH-20261203：finalize/兜底 push 冲突稳健重试（修复00:53Z产物丢失事故）。
旧逻辑 push失败→fetch+rebase→冲突即abort+exit1→该轮全部产物丢失且GitHub发失败邮件。
新逻辑：push失败→fetch+rebase；冲突文件按类型自动union合并后continue再push（最多3轮）：
  · *.jsonl（append-only逐tick语料）＝远端行＋本地新增行（按整行去重，保序）；
  · *.json（ledger/索引/快照）＝递归合并：dict键并集、list拼接去重、标量取本地（本轮更新产物）；
  · data/**、dashboard_app/static/*.html 与根目录*大表.html（每轮重建的派生产物）＝取本地版本；
  · 其余文件（代码/配置）冲突＝不自动解决，abort并exit 1（宁可失败也不覆盖代码）。
append-only红线：union只增不删；远端已有条目一律保留。不构成投注建议。

CORR-REGEN-PUSH-A1-20261209（plan_v3 A1，16:07Z门拼接事故根治）：
  可再生权威工件（REGEN_FILES：gate119/gate120/filter/reg39＋根三张大表HTML＋fb_bigtable_ledger[row_id键控]）＝单写者派生产物，
  绝不参与文本/JSON union合并（list拼接＝qualified_pairs重复膨胀事故根因）：
  ① 冲突时取上游(:2)原字节＋记待再生清单（.git/push_regen_pending.json，跟踪树外）；
  ② rebase完成后（或推送前对账不一致时）依序确定性再生：
     recalc_quality_v128.py → build_main_v39.py → fb_bigtable_v19.py，再生后commit；
  ③ 每次push前三方对账（容差1e-9）：gate119 qualified_pairs↔arms tier↔gate120逐臂
     ↔filter.kept(retro_arm桥接)↔reg39 all/cur n/k；fb qualified_pairs↔t60 tier。
     对账不一致→再生一次→仍不一致→禁推exit 1（产物保留本地commit，下轮重试）。
用法：python3 git_push_retry.py [max_push_tries=3]（调用方须先commit；在仓库根运行）
"""
import json, os, random, subprocess, sys, time

MAX_TRIES = int(sys.argv[1]) if len(sys.argv) > 1 else 3

# CORR-CI-REGEN-SKIP-20261210（用户批准「最小安全止血」）：CI执行仓再生链必缺输入——
# recalc_quality_v130依赖158MB冻结数据集dataset_fb_ext_v2.json（.gitignore排除，远端404）＋
# 部分workflow runner未装numpy＋脚本硬编码/workspace路径。对账一旦不一致触发再生即崩→禁推exit1
# →每轮一封GitHub失败邮件（邮件轰炸根因）。CI上再生失败时仍禁推（红线不放宽：绝不推送不一致产物），
# 但诚实披露后exit0不再报failure；沙箱本地轮询为主写者，CI兜底本轮不推送（产物随runner销毁）。
ON_CI = os.environ.get('GITHUB_ACTIONS') == 'true'


def ci_no_push(reason):
    msg = f'[git_push_retry] CI禁推(exit0诚实披露): {reason}（不推送、不报failure；本地轮询主写）'
    print(msg, flush=True)
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if summ:
        try:
            with open(summ, 'a', encoding='utf-8') as fh:
                fh.write(f'\n> ⚠️ CI兜底本轮禁推（再生输入缺失，红线不放宽，未推送）：{reason}\n')
        except Exception:
            pass
    return 0

# CORR-REGEN-PUSH-A1：可再生工件＝唯一写者原则（gate/filter由recalc写；reg39＋NBA两HTML由
# build_main_v39写；football HTML由fb_bigtable_v19写）。冲突取上游＋再生，禁union。
REGEN_FILES = (
    'data/research/_model_archive/quality_gate_v119.json',
    'data/research/_model_archive/quality_gate_v120.json',
    'data/research/model_registry_filter.json',
    'data/research/_model_archive/nba_weights_registry_v40.json',
    'nba_优质模型逐场大表.html',
    '篮球_研究存档大表.html',
    'football_优质模型逐场大表.html',
    # CORR-REGEN-PUSH-A1-EXT-20261209：fb_bigtable_ledger＝row_id键控单写者 ledger（唯一写者 fb_bigtable_v19）。
    # list-union 会把同一 row_id 的本地/上游批路由元数据变体（batch_id/freeze_bj/source 不同、实质字段全同）
    # 当不同条目双保留 → row_id 重复 → 再生时 OrderedDict 去重行数缩水 → G1 append-only 误报禁推
    # （2026-12-09 01:50Z 实测 1272 行含 90 重复 vs 上游 1182 唯一）。同 gate 拼接事故一类：键控工件禁 union，
    # 冲突取上游＋fb_bigtable_v19 再生（merge 逻辑自会按 row_id 合并最新批路由）。
    'data/research/fb_bigtable/fb_bigtable_ledger.json',
)
REGEN_SET = set(REGEN_FILES)
# recalc每跑追加的append-only决策台账（再生commit一并带上）
REGEN_LEDGERS = (
    'data/research/nba_govern_v3/govern_decisions_prod_v4.json',
    'data/research/fb_ext_switch_v1/govern_decisions_fb_ext.json',
    'data/research/fb_bigtable/fb_bigtable_ledger.json',
)
REGEN_STEPS = (
    # CORR-FB-EXT-SWITCH-v2（2026-12-09用户批准「确认局限，推进接线」）：权威重算v128→v130（足球59维冻结输入切换，NBA零改动）。
    ('scripts/recalc_quality_v130.py', 900),
    ('data/research/agroup_v86_20261124/build_main_v39.py', 1800),
    ('data/research/fb_bigtable/fb_bigtable_v19.py', 900),
)
TOL = 1e-9


def git(*args, check=False, raw=False):
    # CORR-PUSH-BINARY-20261203：二进制安全。旧text=True严格UTF-8遇.gz冲突blob
    # (git show输出gzip魔数0x1f8b)直接UnicodeDecodeError崩溃→整轮产物丢失。
    # CORR-FINALIZE-PUSH-QUOTEPATH-20261204：core.quotepath默认true把中文文件名转义成\344\274...，
    # 冲突路径无法匹配派生产物规则/ git show取blob失败→误abort；统一关掉quotepath输出原始UTF-8路径。
    r = subprocess.run(['git', '-c', 'core.quotepath=false'] + list(args), capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} rc={r.returncode}: {r.stderr[:300].decode('utf-8', 'replace')}")
    if not raw:
        r.stdout = r.stdout.decode('utf-8', 'replace')
        r.stderr = r.stderr.decode('utf-8', 'replace')
    return r


def repo_root():
    return git('rev-parse', '--show-toplevel', check=True).stdout.strip()


def pending_path():
    gd = git('rev-parse', '--git-dir', check=True).stdout.strip()
    return os.path.join(gd, 'push_regen_pending.json')


def load_pending():
    p = pending_path()
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding='utf-8'))
        except Exception:
            return []
    return []


def mark_pending(path):
    lst = load_pending()
    if path not in lst:
        lst.append(path)
    json.dump(lst, open(pending_path(), 'w', encoding='utf-8'), ensure_ascii=False)


def clear_pending():
    p = pending_path()
    if os.path.exists(p):
        os.remove(p)


def stage_blob(n, path):
    r = git('show', f':{n}:{path}')
    return r.stdout if r.returncode == 0 else None


def merge_json(a, b):
    """a=远端(onto) b=本地(本轮)。dict键并集递归；list拼接去重；标量取b。
    注意：REGEN_FILES绝不走本函数（A1单写者原则），冲突一律取上游后再生。"""
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            out[k] = merge_json(a[k], v) if k in a else v
        return out
    if isinstance(a, list) and isinstance(b, list):
        seen = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in a}
        out = list(a)
        for x in b:
            s = json.dumps(x, sort_keys=True, ensure_ascii=False)
            if s not in seen:
                seen.add(s); out.append(x)
        return out
    return b


def resolve_conflicts():
    """返回True=全部冲突已解决并staged；False=存在不可自动解决冲突（已abort）。"""
    files = git('diff', '--name-only', '--diff-filter=U').stdout.split()
    if not files:
        return True
    for path in files:
        # CORR-REGEN-PUSH-A1-20261209：可再生权威工件冲突＝取上游(:2)原字节＋记待再生清单，
        # rebase完成后确定性再生（禁union：16:07Z事故＝gate list拼接膨胀）。
        if path in REGEN_SET:
            r = git('show', f':2:{path}', raw=True)
            if r.returncode != 0:
                r = git('show', f':3:{path}', raw=True)
            if r.returncode != 0:
                git('rebase', '--abort'); return False
            with open(path, 'wb') as f:
                f.write(r.stdout)
            git('add', '--', path)
            mark_pending(path)
            print(f'[git_push_retry] REGEN取上游待再生: {path}', flush=True)
            continue
        # CORR-FINALIZE-PUSH-ROOTHTML-20261204：根目录三张逐场/存档大表HTML=每轮finalize重建的
        # 派生产物（与data/**同语义取本地）；旧分类误判为代码/配置→abort→整轮push失败（12-04回补轮实测）。
        derived = path.startswith('data/') or (
            path.startswith('dashboard_app/static/') and path.endswith('.html')) or (
            '/' not in path and path.endswith('大表.html'))
        if derived and not (path.endswith('.jsonl') or path.endswith('.json')):
            # 二进制派生产物(.gz/pdf等)＝取本地字节原样写回，绝不走文本解码
            r = git('show', f':3:{path}', raw=True)
            if r.returncode != 0:
                r = git('show', f':2:{path}', raw=True)
            if r.returncode != 0:
                git('rebase', '--abort'); return False
            with open(path, 'wb') as f:
                f.write(r.stdout)
            git('add', '--', path)
            print(f'[git_push_retry] 二进制取本地冲突文件: {path}', flush=True)
            continue
        remote, local = stage_blob(2, path), stage_blob(3, path)
        if remote is None or local is None:
            git('rebase', '--abort'); return False
        if path.endswith('.jsonl'):
            seen = set(remote.splitlines())
            merged = remote.rstrip('\n')
            add = [l for l in local.splitlines() if l not in seen]
            if add:
                merged = (merged + '\n' if merged else '') + '\n'.join(add)
            text = merged + '\n'
        elif path.endswith('.json'):
            try:
                text = json.dumps(merge_json(json.loads(remote), json.loads(local)),
                                  ensure_ascii=False) + '\n'
            except Exception:
                if not derived:
                    git('rebase', '--abort'); return False
                text = local
        elif derived:
            text = local
        else:
            print(f'[git_push_retry] 代码/配置冲突不自动解决: {path}', flush=True)
            git('rebase', '--abort'); return False
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        git('add', '--', path)
        print(f'[git_push_retry] union合并冲突文件: {path}', flush=True)
    return True


def reconcile(root):
    """CORR-REGEN-PUSH-A1：推送前三方对账（gate119↔gate120↔filter↔reg39＋fb）。
    返回错误列表（空=一致）。桥接规则（当前产物实证）：
      filter.kept[mo][mk].retro_arm → gate119.nba.arms[retro_arm][mk]；
      reg39.arms键=f'{mo}_{mk}'（kept前向名，如ENS_eq_raw→ENS_eq）；
      kept(retro)集合==gate非归档面（参与面不变量④）；above_be==(tier=='优质')。"""
    errs = []
    R = root + '/data/research/'
    try:
        g = json.load(open(R + '_model_archive/quality_gate_v119.json', encoding='utf-8'))
        g2 = json.load(open(R + '_model_archive/quality_gate_v120.json', encoding='utf-8'))
        f = json.load(open(R + 'model_registry_filter.json', encoding='utf-8'))
        r = json.load(open(R + '_model_archive/nba_weights_registry_v40.json', encoding='utf-8'))
    except Exception as e:
        return [f'权威工件读取失败: {e!r}']
    arms = g['nba']['arms']
    pairs = [(a, m) for a in arms for m in arms[a]]
    qp = {tuple(x) for x in g['nba']['qualified_pairs']}
    calc = {(a, m) for a, m in pairs if arms[a][m]['tier'] == '优质'}
    if qp != calc:
        errs.append(f'nba qualified_pairs≠tier优质面: 多{sorted(qp - calc)[:5]} 缺{sorted(calc - qp)[:5]}')
    if len(g['nba']['qualified_pairs']) != len(qp):
        errs.append('nba qualified_pairs存在重复条目（拼接事故特征）')
    for a, m in pairs:
        e = arms[a][m]
        if e['qualified'] != (e['tier'] == '优质'):
            errs.append(f'nba {a}:{m} qualified旗与tier不一致')
        if e.get('archived') and e['tier'] == '优质':
            errs.append(f'nba {a}:{m} 归档却优质')
        k = f'{a}:{m}'
        if k not in g2:
            errs.append(f'gate120缺{k}'); continue
        e2 = g2[k]
        if e2['tier'] != e['tier'] or e2['qualified'] != e['qualified']:
            errs.append(f'gate120 {k} tier/qualified不一致')
        if e2['n'] != e['n'] or e2['k'] != e['k'] or abs(e2['roi'] - e['roi']) > TOL:
            errs.append(f'gate120 {k} n/k/roi不一致')
    nonarch = {(a, m) for a, m in pairs if not arms[a][m].get('archived')}
    keptretro = set()
    regkeys = set()
    for mo in f['kept']:
        for mk, e in f['kept'][mo].items():
            a = e.get('retro_arm', mo)
            keptretro.add((a, mk))
            regkeys.add(f'{mo}_{mk}')
            if a not in arms or mk not in arms[a]:
                errs.append(f'filter kept {mo}:{mk} retro_arm={a}不在gate arms'); continue
            ga = arms[a][mk]
            if e['tier'] != ga['tier'] or e['above_be'] != (ga['tier'] == '优质'):
                errs.append(f'filter {mo}:{mk} tier/above_be不一致')
            if e['n'] != ga['n'] or e['k'] != ga['k'] or abs(e['roi'] - ga['roi']) > TOL:
                errs.append(f'filter {mo}:{mk} n/k/roi不一致')
    if keptretro != nonarch:
        errs.append(f'kept(retro)≠非归档面: 多{sorted(keptretro - nonarch)[:5]} 缺{sorted(nonarch - keptretro)[:5]}')
    if not regkeys <= set(r['arms']):
        errs.append(f'reg39缺kept前向臂: {sorted(regkeys - set(r["arms"]))[:5]}')
    # reg39反向桥接：forward_map(arm→前向名)＋kept.retro_arm双射；归档臂(A17)直名；
    # ENS_eq→ENS_eq_raw别名回退。corpus_source=='v128'同源臂逐值强断言（CORR-NBA-PROD-v4门切换同步）；
    # 异源回退臂（现存ENS_eq两市场=t94旧语料）＝存量披露不阻断（门判据零放宽，谱系另报）。
    rev = {}
    for a, mks in g['nba']['forward_map'].items():
        for m, fn in mks.items():
            rev[(fn, m)] = a
    for mo in f['kept']:
        for mk, e in f['kept'][mo].items():
            rev[(mo, mk)] = e.get('retro_arm', mo)
    for key, re_ in r['arms'].items():
        fn, m = key.rsplit('_', 1)
        a = rev.get((fn, m))
        if a is None and fn in arms and m in arms[fn]:
            a = fn
        if a is None and fn + '_raw' in arms and m in arms[fn + '_raw']:
            a = fn + '_raw'
        if a is None:
            errs.append(f'reg39 {key} 无法反向桥接到gate arms'); continue
        if re_.get('corpus_source') != 'v128':
            print(f'[git_push_retry] 对账披露: reg39 {key} corpus_source={re_.get("corpus_source")}≠v128（异源回退，存量谱系）', flush=True)
            continue
        ga = arms[a][m]
        if re_['all']['n'] != ga['n'] or re_['all']['k'] != ga['k']:
            errs.append(f'reg39 {key} all n/k≠gate')
        cur = ga.get('cur') or {}
        if re_['cur']['n'] != cur.get('n') or re_['cur']['k'] != cur.get('k'):
            errs.append(f'reg39 {key} cur n/k≠gate')
    fb = g['fb']['arms']
    fqp = {tuple(x) for x in g['fb']['qualified_pairs']}
    fcalc = {(a, m) for a in fb for m in fb[a] if fb[a][m]['t60']['tier'] == '优质'}
    if fqp != fcalc:
        errs.append(f'fb qualified_pairs≠t60 tier优质面: 多{sorted(fqp - fcalc)[:5]} 缺{sorted(fcalc - fqp)[:5]}')
    if len(g['fb']['qualified_pairs']) != len(fqp):
        errs.append('fb qualified_pairs存在重复条目')
    for a in fb:
        for m in fb[a]:
            e = fb[a][m]['t60']
            if e['qualified'] != (e['tier'] == '优质'):
                errs.append(f'fb {a}:{m} qualified旗与tier不一致')
    return errs


def regenerate(root):
    """依序确定性再生可再生工件（recalc→build_main_v39→fb_bigtable_v19）＋commit。"""
    env = dict(os.environ)
    lib = root + '/.pylibs'
    pp = env.get('PYTHONPATH', '')
    if os.path.isdir(lib) and lib not in pp.split(':'):
        env['PYTHONPATH'] = lib + (':' + pp if pp else '')
    for rel, to in REGEN_STEPS:
        print(f'[git_push_retry] 再生: {rel}', flush=True)
        try:
            r = subprocess.run([sys.executable, root + '/' + rel], cwd=root, env=env,
                               capture_output=True, text=True, errors='replace', timeout=to)
        except subprocess.TimeoutExpired:
            print(f'[git_push_retry] 再生超时{to}s: {rel}', flush=True)
            return False
        if r.returncode != 0:
            print(f'[git_push_retry] 再生失败rc={r.returncode}: {rel}\n{(r.stdout or "")[-500:]}\n{(r.stderr or "")[-500:]}', flush=True)
            return False
    add = [p for p in REGEN_FILES + REGEN_LEDGERS if os.path.exists(root + '/' + p)]
    git('add', '--', *add, check=True)
    if git('diff', '--cached', '--quiet').returncode != 0:
        git('commit', '-m', 'regen: A1可再生工件确定性再生（recalc→build_main_v39→fb_bigtable_v19）＋三方对账', check=True)
        print('[git_push_retry] 再生产物已commit', flush=True)
    return True


def main():
    root = repo_root()
    for i in range(1, MAX_TRIES + 1):
        # CORR-REGEN-PUSH-A1：每次push前三方对账；不一致→再生一次→仍不一致→禁推。
        errs = reconcile(root)
        if errs:
            print(f'[git_push_retry] 对账不一致({len(errs)}项): {errs[:6]}', flush=True)
            if not regenerate(root):
                if ON_CI:
                    return ci_no_push('再生失败（CI缺冻结数据集/依赖）')
                print('[git_push_retry] 再生失败，禁推（产物保留本地commit）', flush=True)
                return 1
            errs = reconcile(root)
            if errs:
                print(f'[git_push_retry] 再生后仍不一致，禁推: {errs[:6]}', flush=True)
                return 1
            print('[git_push_retry] 再生后三方对账一致', flush=True)
        pu = git('push', 'origin', 'HEAD:main')
        if pu.returncode == 0:
            print(f'[git_push_retry] push成功（第{i}次）', flush=True)
            clear_pending()
            return 0
        print(f'[git_push_retry] push失败第{i}次: {pu.stderr[:200]}', flush=True)
        git('fetch', 'origin', 'main', check=True)
        rb = git('rebase', 'origin/main')
        hops = 0
        while rb.returncode != 0 and hops < 10:
            hops += 1
            if not resolve_conflicts():
                print('[git_push_retry] 冲突不可自动解决，已abort（产物保留在本地commit）', flush=True)
                return 1
            env = dict(os.environ, GIT_EDITOR='true')
            rb = subprocess.run(['git', 'rebase', '--continue'], capture_output=True,
                                text=True, encoding='utf-8', errors='replace', env=env)
        if rb.returncode != 0:
            git('rebase', '--abort')
            print('[git_push_retry] rebase未能完成，已abort', flush=True)
            return 1
        # CORR-REGEN-PUSH-A1：rebase后待再生清单非空，或本地commit触及REGEN面（含git静默
        # 自动合并的JSON行级合并）→ 一律确定性再生，杜绝上游新门被本地旧门覆盖/拼接。
        touched = set(git('diff', '--name-only', 'origin/main', 'HEAD').stdout.split()) & REGEN_SET
        if load_pending() or touched:
            print(f'[git_push_retry] rebase后再生（pending={load_pending()} touched={sorted(touched)}）', flush=True)
            if not regenerate(root):
                if ON_CI:
                    return ci_no_push('rebase后再生失败（CI缺冻结数据集/依赖）')
                print('[git_push_retry] rebase后再生失败，禁推（产物保留本地commit）', flush=True)
                return 1
            clear_pending()
        # CORR-PUSH-BACKOFF-20261206：无退避时3次重试6秒内耗尽，与并发CI push窗口硬撞
        # （12-06伤病回补轮cannot lock ref实证）。指数退避＋抖动，拉开重试间隔。
        if i < MAX_TRIES:
            nap = min(60, 5 * (2 ** (i - 1))) + random.uniform(0, 5)
            print(f'[git_push_retry] 退避{nap:.1f}s后重试', flush=True)
            time.sleep(nap)
    print('[git_push_retry] 重试耗尽仍push失败', flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
