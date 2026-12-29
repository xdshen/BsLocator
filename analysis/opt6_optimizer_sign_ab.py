"""
Step-1 follow-up: factorial experiment separating optimizer ill-conditioning from
vertical-pattern angle sign convention (offline only, no app changes).

Factors:
  Optimizer O0 (kt_app)  : App's current projected-gradient optimizer (cached from opt5).
                           4 starts, initial azimuth toward weakest point, min-Huber pick.
  Optimizer O1 (opt1_orig): Unit-box [0,1]^8 projected L-BFGS (two-loop m=10, gamma-scaled H0),
                           non-monotone line search window M=5 on projected displacement
                           (crosses the 25 dB FBR step wall), projected-gradient probe fallback,
                           min-Huber pick. 4 starts, original initial azimuths. Pure Kotlin-portable.
  Optimizer + init-az O2 (opt2_away): same as O1 but initial azimuth rotated +180 deg
                           (main lobe points away from weakest point, as docs describe).
  Multi-start O3 (opt3_both): O1 solver with 8 starts (4 positions x {toward, away} initial azimuth).
  Reference (scipy_lb)   : SciPy L-BFGS-B on unit box (monotone Armijo, cached from opt5).

Sign factor:
  M0 = elev + tilt (current code)
  M1 = elev - tilt (boresight at downward look angle tilt)

Cohorts (same as opt5): early flat routes (session 2..19, route alt p95-p5 <= 25 m),
per_route (session_id, ECI, n>=50) and pooled (ECI across those routes, n>=50).

Prerequisite: run analysis/opt5_vertical_sign.py once first (generates the
opt5_vs_{kt,scaled}_{per_route,pooled}.csv caches reused for kt_app and scipy_lb).

Usage:
  python analysis/opt6_optimizer_sign_ab.py [--limit K] [--reuse] [--skip-maps]
"""
import os

for _v in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_v, '1')

import argparse
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import wilcoxon

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt5_vertical_sign as base

OUT = base.OUT

METHOD_ORDER = ['kt_app', 'opt1_orig', 'opt2_away', 'opt3_both', 'scipy_lb']
METHOD_LABEL = {
    'kt_app': 'App当前优化器',
    'opt1_orig': '新优化器(原初值)',
    'opt2_away': '新优化器+背离初值',
    'opt3_both': '新优化器+8起点',
    'scipy_lb': 'scipy-LBFGS参照',
}


def minimize_u(fun_grad, u0, max_iter=400, m=10, nonmono_M=5, pg_tol=1e-4):
    """Projected L-BFGS on the unit box [0,1]^d. Pure numpy, Kotlin-portable."""
    u = np.clip(np.asarray(u0, float).copy(), 0.0, 1.0)
    f, g = fun_grad(u)
    s_hist, y_hist = [], []
    recent = [f]
    best_f, best_u = f, u.copy()
    last_best_it = 0
    evals = 1
    it = 0

    def two_loop(g_vec):
        q = g_vec.copy()
        alphas = []
        for s, y in zip(reversed(s_hist), reversed(y_hist)):
            rho = 1.0 / np.dot(y, s)
            a = rho * np.dot(s, q)
            alphas.append(a)
            q -= a * y
        gamma = 1.0
        if s_hist:
            s, y = s_hist[-1], y_hist[-1]
            gamma = min(max(np.dot(s, y) / max(np.dot(y, y), 1e-30), 1e-8), 1e8)
        r = gamma * q
        for (s, y), a in zip(zip(s_hist, y_hist), reversed(alphas)):
            rho = 1.0 / np.dot(y, s)
            b = rho * np.dot(y, r)
            r += s * (a - b)
        return -r

    for it in range(max_iter):
        at_bound_out = ((u <= 0.0) & (g > 0.0)) | ((u >= 1.0) & (g < 0.0))
        pg = np.where(at_bound_out, 0.0, g)
        if math.sqrt(float(np.dot(pg, pg))) < pg_tol:
            break

        d = two_loop(pg)
        d[at_bound_out] = 0.0
        gd = float(np.dot(g, d))
        if not np.all(np.isfinite(d)) or gd >= -1e-12 * float(np.dot(pg, pg)):
            s_hist, y_hist = [], []
            d = -pg.copy()

        alpha = 1.0 if s_hist else min(1.0, 0.05 / max(float(np.max(np.abs(d))), 1e-12))
        f_ref = max(recent[-nonmono_M:])
        accepted = False
        for _ls in range(20):
            u_t = np.clip(u + alpha * d, 0.0, 1.0)
            du = u_t - u
            slope = float(np.dot(g, du))
            f_t, g_t = fun_grad(u_t)
            evals += 1
            if f_t <= f_ref + 1e-4 * min(0.0, slope):
                accepted = True
                break
            alpha *= 0.5

        if not accepted:
            norm_inf = max(float(np.max(np.abs(pg))), 1e-12)
            u_t = np.clip(u - (0.005 / norm_inf) * pg, 0.0, 1.0)
            f_t, g_t = fun_grad(u_t)
            evals += 1
            if f_t < f:
                s_hist, y_hist = [], []
                u, f, g = u_t, f_t, g_t
                recent.append(f)
                if f < best_f - 1e-12:
                    best_f, best_u, last_best_it = f, u.copy(), it
                continue
            else:
                break

        s = u_t - u
        y = g_t - g
        sy = float(np.dot(s, y))
        if sy > 1e-12 * math.sqrt(float(np.dot(s, s)) * float(np.dot(y, y)) + 1e-30):
            s_hist.append(s)
            y_hist.append(y)
            if len(s_hist) > m:
                s_hist.pop(0)
                y_hist.pop(0)
        u, f, g = u_t, f_t, g_t
        recent.append(f)
        if f < best_f - 1e-12:
            best_f, best_u, last_best_it = f, u.copy(), it
        if it - last_best_it > 80:
            break

    return best_u, best_f, it + 1, evals


def estimate_optfix(pts, signed, az_mode):
    lo, hi = base.box_bounds(pts)
    span = hi - lo
    orig = base.kotlin_initial_guesses(pts)
    away = [np.array([p[0], p[1], (p[2] + 180.0) % 360.0, p[3], p[4], p[5], p[6], p[7]])
            for p in orig]
    if az_mode == 'orig':
        inits = orig
    elif az_mode == 'away':
        inits = away
    elif az_mode == 'both':
        inits = orig + away
    else:
        raise ValueError(az_mode)

    best_f, best_p = float('inf'), None
    sum_it, sum_ev = 0.0, 0.0
    for init in inits:
        u0 = np.clip((init - lo) / span, 0.0, 1.0)

        def fg(u):
            l, g = base.predict_and_grad(lo + u * span, pts, signed)
            return l, g * span

        bu, bf, n_it, n_ev = minimize_u(fg, u0)
        sum_it += n_it
        sum_ev += n_ev
        if bf < best_f:
            best_f, best_p = bf, lo + bu * span
    return best_p, best_f, sum_it / len(inits), sum_ev / len(inits)


def self_check():
    rng = np.random.default_rng(7)
    A = rng.normal(size=(8, 8))
    H = A @ A.T + np.eye(8)
    tgt = np.full(8, 0.3)
    bu, bf, _, _ = minimize_u(lambda u: (0.5 * float((u - tgt) @ H @ (u - tgt)), H @ (u - tgt)),
                              np.full(8, 0.9))
    assert bf < 1e-7, f'quadratic convergence failed: {bf}'
    print(f'[self-check] unit-box L-BFGS quadratic loss={bf:.2e} OK', flush=True)

    _, per_route, _ = base.load_cohorts()
    pts = per_route[0]['pts']
    for signed in (False, True):
        p, hf, _, _ = estimate_optfix(pts, signed, 'orig')
        hs = base.huber_loss(p, pts, signed)
        assert abs(hs - hf) < 1e-6 * max(1.0, abs(hf)), 'returned best params loss mismatch'
    print('[self-check] optfix returned params match Huber loss OK', flush=True)


def _fit_pair_metrics(pf, pe, po, pts, signed):
    cv_eo = base.rmse(pe, pts[1::2], signed)
    cv_oe = base.rmse(po, pts[0::2], signed)
    return dict(rmse=base.rmse(pf, pts, signed), cv=0.5 * (cv_eo + cv_oe),
                pos_stab=math.hypot(pe[0] - po[0], pe[1] - po[1]),
                az_stab=abs((pe[2] - po[2] + 180.0) % 360.0 - 180.0))


def eval_cell(task):
    cell, method = task
    az_mode = method.split('_', 1)[1]
    t0 = time.time()
    pts = cell['pts']
    out = {}
    for tag, signed in [('0', False), ('1', True)]:
        pf, hf, it_f, ev_f = estimate_optfix(pts, signed, az_mode)
        pe, _, it_e, _ = estimate_optfix(pts[0::2], signed, az_mode)
        po, _, it_o, _ = estimate_optfix(pts[1::2], signed, az_mode)
        m = _fit_pair_metrics(pf, pe, po, pts, signed)
        out[tag] = (pf, m, it_f, ev_f)

    row = dict(kind=cell['kind'], method=method, session_id=cell['session_id'],
               eci=cell['eci'], n=cell['n'], alt_span=round(cell['alt_span'], 1))
    for tag in ('0', '1'):
        pf, m, it_f, ev_f = out[tag]
        for k, v in m.items():
            row[f'{k}{tag}'] = v
        row[f'tilt{tag}'] = pf[4]
        row[f'h{tag}'] = pf[5]
        row[f'az{tag}'] = pf[2] % 360.0
        row[f'bw{tag}'] = pf[3]
        row[f'n_exp{tag}'] = pf[6]
        row[f'x{tag}'] = pf[0]
        row[f'y{tag}'] = pf[1]
        row[f'cov{tag}'] = base.angular_coverage_deg(pts, pf[0], pf[1])
        row[f'iters{tag}'] = it_f
        row[f'evals{tag}'] = ev_f
    row['pos_shift_m'] = math.hypot(row['x0'] - row['x1'], row['y0'] - row['y1'])
    row['az_shift_deg'] = abs((row['az0'] - row['az1'] + 180.0) % 360.0 - 180.0)
    row['sec'] = round(time.time() - t0, 1)
    return row


def _paired_line(name, v0, v1):
    v0, v1 = np.asarray(v0, float), np.asarray(v1, float)
    wins = int((v1 < v0 - 1e-9).sum())
    ties = int((np.abs(v1 - v0) <= 1e-9).sum())
    losses = int((v1 > v0 + 1e-9).sum())
    try:
        p = wilcoxon(v0, v1).pvalue if wins + losses > 0 else 1.0
    except Exception:
        p = float('nan')
    return (f'  {name:28s}: {np.mean(v0):6.2f}->{np.mean(v1):6.2f} (mean) '
            f'{np.median(v0):6.2f}->{np.median(v1):6.2f} (med) | '
            f'后/前者 胜:平:负 {wins}/{ties}/{losses}, p={p:.3f}')


def print_method_table(all_df, label):
    print(f'\n================ {label} ================')
    header = (f'{"method":11s} | {"M0 CV(med)":12s} {"M1 CV(med)":12s} {"CV胜:负":7s} | '
              f'{"M0 posSt(med)":12s} {"M1 posSt(med)":12s} | {"M0 tiltMed":9s} {"M1 tiltMed":9s} | '
              f'{"M0 hMed":7s} {"M1 hMed":7s}')
    print(header)
    print('-' * len(header))
    for m in METHOD_ORDER:
        d = all_df[all_df.method == m]
        if len(d) == 0:
            continue
        cw = int((d.cv1 < d.cv0 - 1e-9).sum())
        cl = int((d.cv1 > d.cv0 + 1e-9).sum())
        print(f'{m:11s} | {d.cv0.mean():5.2f}({d.cv0.median():4.2f}) {d.cv1.mean():5.2f}({d.cv1.median():4.2f}) '
              f'{cw:3d}:{cl:<3d} | {d.pos_stab0.median():12.1f} {d.pos_stab1.median():12.1f} | '
              f'{d.tilt0.median():9.2f} {d.tilt1.median():9.2f} | {d.h0.median():7.1f} {d.h1.median():7.1f}')


def print_factorial_details(all_df):
    pivot = {m: all_df[all_df.method == m].set_index(['session_id', 'eci']) for m in METHOD_ORDER if len(all_df[all_df.method == m])}
    if 'kt_app' not in pivot or 'opt1_orig' not in pivot:
        return

    print('\n--- 1) 符号效应：在同一优化器内部比较 M1 vs M0（胜率越高越好）---')
    for m in ['kt_app', 'opt1_orig', 'opt2_away', 'opt3_both']:
        d = all_df[all_df.method == m]
        if len(d) < 5:
            continue
        print(f'[{m}]')
        print(_paired_line('CV RMSE (M0->M1)', d.cv0, d.cv1))
        print(_paired_line('in-sample RMSE (M0->M1)', d.rmse0, d.rmse1))
        print(_paired_line('半折位置差 (M0->M1)', d.pos_stab0, d.pos_stab1))
        print(_paired_line('半折方位角差 (M0->M1)', d.az_stab0, d.az_stab1))

    print('\n--- 2) 优化器效应：固定模型（M0 或 M1），比较新优化器 vs App 当前优化器 ---')
    k = pivot['kt_app']
    for om in ['opt1_orig', 'opt2_away', 'opt3_both', 'scipy_lb']:
        if om not in pivot:
            continue
        o = pivot[om].loc[k.index]
        print(f'[{om} minus kt_app]')
        for sfx, mtag in [('0', 'M0'), ('1', 'M1')]:
            print(f'  {mtag}: ' + _paired_line(f'CV RMSE ({om} vs App)', k[f'cv{sfx}'].values, o[f'cv{sfx}'].values).strip()[2:])
            print(f'  {mtag}: ' + _paired_line(f'半折位置差 ({om} vs App)', k[f'pos_stab{sfx}'].values, o[f'pos_stab{sfx}'].values).strip()[2:])

    print('\n--- 3) 端到端：当前手机方案 (kt_app, M0) vs 组合修正方案 (新优化器, M1) ---')
    for om in ['opt1_orig', 'opt2_away', 'opt3_both', 'scipy_lb']:
        if om not in pivot:
            continue
        o = pivot[om].loc[k.index]
        print(f'[{om} + M1  vs  kt_app + M0]')
        print(_paired_line('CV RMSE', k.cv0, o.cv1))
        print(_paired_line('in-sample RMSE', k.rmse0, o.rmse1))
        print(_paired_line('半折位置差', k.pos_stab0, o.pos_stab1))
        print(_paired_line('半折方位角差', k.az_stab0, o.az_stab1))
        print(f'  组合位置相对当前App移动: 中位 {np.median(np.hypot(o.x1-k.x0, o.y1-k.y0)):.1f} m')


def make_factorial_plot(all_df, cohort_name):
    import matplotlib.pyplot as plt
    plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei', 'DejaVu Sans']
    plt.rcParams['axes.unicode_minus'] = False

    present = [m for m in METHOD_ORDER if len(all_df[all_df.method == m]) > 0]
    xs = np.arange(len(present))
    labels = [METHOD_LABEL[m] for m in present]

    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    c, b = '#C5504B', '#1E88E5'

    def bars(ax, col0, col1, title, ylab):
        v0 = [all_df[all_df.method == m][col0].median() for m in present]
        v1 = [all_df[all_df.method == m][col1].median() for m in present]
        ax.bar(xs - 0.2, v0, 0.38, color=c, alpha=0.8, label='M0 原符号')
        ax.bar(xs + 0.2, v1, 0.38, color=b, alpha=0.8, label='M1 修正符号')
        ax.set_xticks(xs)
        ax.set_xticklabels(labels, rotation=15, fontsize=9)
        ax.set_title(title)
        ax.set_ylabel(ylab)
        ax.legend()
        ax.grid(axis='y', alpha=0.25)

    bars(axes[0, 0], 'cv0', 'cv1', '交叉验证 CV RMSE 中位数（越低越好）', 'dB')
    bars(axes[0, 1], 'pos_stab0', 'pos_stab1', '半折位置差中位数（越低越稳）', 'm')
    bars(axes[1, 0], 'rmse0', 'rmse1', '样本内 RMSE 中位数', 'dB')
    bars(axes[1, 1], 'tilt0', 'tilt1', '拟合下倾角中位数', 'deg')

    fig.suptitle(f'优化器 × 垂直符号 因子对照（{cohort_name}，样本中位数）', fontsize=14)
    plt.tight_layout()
    out = OUT / f'opt6_factorial_{cohort_name}.png'
    fig.savefig(out, dpi=150, bbox_inches='tight')
    plt.close(fig)
    print('saved', out, flush=True)


def make_end_to_end_maps(cell_lookup, df_kt, df_opt, opt_name, cohort_name):
    """Compare current app solution (kt_app, M0, red) vs proposed fix (opt_name, M1, blue)."""
    try:
        import matplotlib.pyplot as plt
        import contextily as ctx
    except Exception as e:
        print('skip maps:', e, flush=True)
        return

    plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei', 'DejaVu Sans']
    plt.rcParams['axes.unicode_minus'] = False

    k = df_kt.set_index(['session_id', 'eci'])
    o = df_opt.set_index(['session_id', 'eci'])
    common = k.index.intersection(o.index)
    k, o = k.loc[common], o.loc[common]

    cv_gain = (k.cv0 - o.cv1).sort_values(ascending=False).index.tolist()
    stab_gain = (k.pos_stab0 - o.pos_stab1).sort_values(ascending=False).index.tolist()
    stab_loss = (o.pos_stab1 - k.pos_stab0).sort_values(ascending=False).index.tolist()
    shift = np.hypot(o.x1 - k.x0, o.y1 - k.y0).sort_values(ascending=False).index.tolist()

    picks = []
    for tag, idxs, quota in [('CV改善最大', cv_gain, 2), ('稳定性改善最大', stab_gain, 2),
                             ('稳定性变差(反例)', stab_loss, 2), ('位置移动最大', shift, 4)]:
        added = 0
        for key in idxs:
            if key not in [p[0] for p in picks]:
                picks.append((key, tag))
                added += 1
                if added >= quota:
                    break
    for key in shift:
        if len(picks) >= 8:
            break
        if key not in [p[0] for p in picks]:
            picks.append((key, '位置移动较大'))

    for page, chunk in enumerate([picks[:4], picks[4:8]], start=1):
        if not chunk:
            continue
        fig, axes = plt.subplots(2, 2, figsize=(16, 15))
        for ax, (key, tag) in zip(axes.flat, chunk):
            kr, orow = k.loc[key], o.loc[key]
            c = cell_lookup[key]
            pts, lat0, lng0 = c['pts'], c['lat0'], c['lng0']
            pa = np.array([kr.x0, kr.y0, kr.az0, kr.bw0, kr.tilt0, kr.h0, kr.n_exp0, -50.0])
            pb = np.array([orow.x1, orow.y1, orow.az1, orow.bw1, orow.tilt1, orow.h1, orow.n_exp1, -50.0])

            lat_p, lng_p = base.enu_to_ll(pts[:, 0], pts[:, 1], lat0, lng0)
            conv = np.array([base.wgs84_to_gcj02(la, ln) for la, ln in zip(lat_p, lng_p)])
            ax.scatter(conv[:, 1], conv[:, 0], c=pts[:, 2], cmap='RdYlGn', s=14, alpha=0.85,
                       edgecolor='none', zorder=4)

            for p, color, label in [
                (pa, '#C5504B', f'当前手机算法 (CV {kr.cv0:.2f}, 半折差 {kr.pos_stab0:.0f}m)'),
                (pb, '#1E88E5', f'组合修正 {opt_name}+M1 (CV {orow.cv1:.2f}, 半折差 {orow.pos_stab1:.0f}m)'),
            ]:
                rad = base.sector_radius(p, pts)
                sx, sy = base.sector_ll(p[0], p[1], p[2], p[3], rad, lat0, lng0)
                conv_s = np.array([base.wgs84_to_gcj02(la, ln) for la, ln in zip(sy, sx)])
                ax.fill(conv_s[:, 1], conv_s[:, 0], color=color, alpha=0.13, zorder=2)
                ax.plot(conv_s[:, 1], conv_s[:, 0], color=color, lw=1.4, alpha=0.8, zorder=3)
                lat_s, lng_s = base.enu_to_ll(p[0], p[1], lat0, lng0)
                gs_lat, gs_lng = base.wgs84_to_gcj02(lat_s, lng_s)
                ax.scatter(gs_lng, gs_lat, marker='*', s=480, color=color,
                           edgecolor='k', linewidth=1.2, zorder=6, label=label)

            la0_, ln0_ = base.enu_to_ll(pa[0], pa[1], lat0, lng0)
            la1_, ln1_ = base.enu_to_ll(pb[0], pb[1], lat0, lng0)
            ga = base.wgs84_to_gcj02(la0_, ln0_)
            gb = base.wgs84_to_gcj02(la1_, ln1_)
            ax.plot([ga[1], gb[1]], [ga[0], gb[0]], 'k--', lw=1.5, alpha=0.6, zorder=5)

            ax.set_title(
                f'{tag} | ECI {int(key[1])} (n={int(kr.n)}, 视角覆盖 现 {kr.cov0:.0f}° / 新 {orow.cov1:.0f}°)\n'
                f'现方案: 方位 {kr.az0:.0f}° tilt {kr.tilt0:.1f}° h {kr.h0:.1f}m | '
                f'新方案: 方位 {orow.az1:.0f}° tilt {orow.tilt1:.1f}° h {orow.h1:.1f}m\n'
                f'两星相距 {math.hypot(orow.x1-kr.x0, orow.y1-kr.y0):.0f} m，点色=RSRP (绿强红弱)', fontsize=10)
            ax.legend(loc='upper right', fontsize=9)
            try:
                ctx.add_basemap(ax, crs='EPSG:4326', source=base.GAODE_TILES, zoom=16)
            except Exception as e:
                print(f'basemap failed for {key}: {e}', flush=True)
                ax.set_aspect('equal', adjustable='datalim')
                ax.grid(alpha=0.3)

        for j in range(len(chunk), 4):
            axes.flat[j].axis('off')

        fig.suptitle(f'端到端对比（{cohort_name}）：当前手机算法 (红) vs 优化器+符号组合修正 (蓝)', fontsize=14)
        plt.tight_layout()
        out = OUT / f'opt6_e2e_map_{cohort_name}_{page}.png'
        fig.savefig(out, dpi=150, bbox_inches='tight')
        plt.close(fig)
        print('saved', out, flush=True)


def run_opt_method(cells, method, workers):
    t0 = time.time()
    rows = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(eval_cell, (c, method)) for c in cells]
        for fut in as_completed(futs):
            rows.append(fut.result())
            if len(rows) % 10 == 0 or len(rows) == len(cells):
                print(f'  [{method}] {len(rows)}/{len(cells)} ({time.time()-t0:.1f}s)', flush=True)
    return pd.DataFrame(rows)


def load_cached_opt5(method, cohort_name, n_expected, cells):
    p = OUT / f'opt5_vs_{method}_{cohort_name}.csv'
    df = pd.read_csv(p)
    if len(df) != n_expected:
        raise RuntimeError(f'Cached {p} has {len(df)} rows, expected {n_expected}')
    df = df.copy()
    df['method'] = 'kt_app' if method == 'kt' else 'scipy_lb'
    return df


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--reuse', action='store_true')
    parser.add_argument('--skip-maps', action='store_true')
    args = parser.parse_args()

    self_check()
    flat_sids, per_route, pooled = base.load_cohorts()
    workers = min(20, os.cpu_count() or 4)
    new_methods = ['opt1_orig', 'opt2_away', 'opt3_both']

    for cohort_name, cells in [('per_route', per_route), ('pooled', pooled)]:
        if args.limit > 0:
            cells = cells[:args.limit]

        frames = []
        for src_m in ('kt', 'scaled'):
            if args.limit == 0:
                frames.append(load_cached_opt5(src_m, cohort_name, len(cells), cells))

        for m in new_methods:
            p = OUT / f'opt6_{m}_{cohort_name}.csv'
            if args.reuse and args.limit == 0 and p.exists():
                cand = pd.read_csv(p)
                want = {(c['session_id'], c['eci']) for c in cells}
                have = set(zip(cand.session_id.astype(int), cand.eci.astype(int)))
                if len(cand) == len(cells) and want == have:
                    print(f'Reusing {p.name}', flush=True)
                    frames.append(cand)
                    continue
            print(f'\nRunning {m} on {cohort_name} ({len(cells)} cells)...', flush=True)
            df = run_opt_method(cells, m, workers)
            df.to_csv(p, index=False, encoding='utf-8-sig')
            frames.append(df)

        all_df = pd.concat(frames, ignore_index=True)
        order_map = {m: i for i, m in enumerate(METHOD_ORDER)}
        all_df['_ord'] = all_df.method.map(order_map)
        all_df = all_df.sort_values(['_ord', 'session_id', 'eci']).drop(columns=['_ord'])
        if args.limit == 0:
            all_df.to_csv(OUT / f'opt6_all_methods_{cohort_name}.csv', index=False, encoding='utf-8-sig')
            print_method_table(all_df, f'{cohort_name} 总览（n={len(cells)}）')
            sub = all_df[all_df.n >= 100]
            print_method_table(sub, f'{cohort_name} 密集子集 n>=100')
            print_factorial_details(all_df)
            make_factorial_plot(all_df, cohort_name)

            if not args.skip_maps:
                # Choose best new optimizer by M1 CV mean
                cand_ms = [m for m in ('opt1_orig', 'opt2_away', 'opt3_both') if len(all_df[all_df.method == m])]
                best_m = min(cand_ms, key=lambda m: all_df[all_df.method == m].cv1.mean())
                print(f'Best M1 CV mean method on {cohort_name}: {best_m}')
                cell_lookup = {(c['session_id'], c['eci']): c for c in cells}
                make_end_to_end_maps(cell_lookup, all_df[all_df.method == 'kt_app'],
                                     all_df[all_df.method == best_m], best_m, cohort_name)

            # Cost report
            print(f'\n--- Compute cost ({cohort_name}, per-start average outer iters / loss+grad evals; opt3_both has 2x starts per fit) ---')
            for m in ('opt1_orig', 'opt2_away', 'opt3_both'):
                d = all_df[all_df.method == m]
                if len(d):
                    print(f'  {m:11s}: M0 iters={d.iters0.mean():.0f} evals={d.evals0.mean():.0f} | '
                          f'M1 iters={d.iters1.mean():.0f} evals={d.evals1.mean():.0f} | '
                          f'avg wall time per cell (all 6 fits both models)={d.sec.mean():.2f}s')


if __name__ == '__main__':
    main()
