"""
Step-1 offline evaluation: vertical-pattern angle sign convention (no altitude used).

M0 (current BaseStationEstimator.kt):
  elev = deg(atan2(h - UE_H, d))          (angle of BS above UE, positive)
  dEl  = elev + tilt
M1 (boresight at downward look angle tilt):
  dEl  = deg(atan2(h - UE_H, d)) - tilt   (downward look angle minus downtilt)

Both use identical signal model otherwise: horizontal path loss distance d,
3GPP vertical HPBW fixed at 10 deg, hard 30 dB clip (model A), FBR -25 dB step
at |dAz| > 90 deg, Huber delta = 5 dB, 8 box bounds unchanged.

Three optimizer protocols isolate formula effect from optimizer ill-conditioning:
  scaled_lb : L-BFGS-B on parameters scaled to unit box [0,1]^8, maxiter=1000,
              maxls=50, min-Huber multi-start selection (well-converged reference).
  kt_pg     : faithful port of BaseStationEstimator.optimize (projected gradient,
              Armijo with unprojected dir + 0.001*grad fallback, bestLoss tracking,
              500 outer iterations, selection by sqrt(bestLoss/N) like Kotlin).
Legacy unscaled L-BFGS-B is also run for reference on the per-route cohort.

Cohorts (all from early flat routes, sessions 2..19, 2026-09-03..2026-09-06,
route non-zero altitude p95-p5 <= 25 m; valid points: eci>0, 0<gps_accuracy<15,
rsrp != 2147483647):
  per_route : grouped by (session_id, ECI), n >= 50
  pooled    : grouped by ECI across those flat routes, n >= 50

Usage:
  python analysis/opt5_vertical_sign.py [--limit K] [--skip-maps]
"""
import os

for _v in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_v, '1')

import argparse
import math
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import wilcoxon

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ab_compare_vbw import (EARTH_R, UE_H, MAX_ATTEN, FBR, DELTA, V_BW_FIXED,
                            bounds_for, initial_guesses)

DB = Path(__file__).resolve().parent.parent / '_archive' / 'latest_db.sqlite'
OUT = Path(__file__).resolve().parent.parent / '_archive'

MIN_PTS = 50
MAX_GPS_ACC = 15.0
RSRP_INVALID = 2147483647
MAX_ROUTE_ALT_SPAN = 25.0
MAX_SESSION_ID = 19

GAODE_TILES = ('https://webrd01.is.autonavi.com/appmaptile?'
               'lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}')


def predict(params, pts, signed):
    bx, by, az, bw, tilt, h, n, p0 = params[:8]
    dx = pts[:, 0] - bx
    dy = pts[:, 1] - by
    d = np.maximum(np.hypot(dx, dy), 1.0)
    k = 180.0 / math.pi
    dAz = (k * np.arctan2(dx, dy) - az + 180.0) % 360.0 - 180.0
    psi_down = k * np.arctan2(h - UE_H, d)
    dEl = psi_down - tilt if signed else psi_down + tilt
    pl = p0 - 10.0 * n * np.log10(d)
    h_gain = -np.minimum(12.0 * (dAz / bw) ** 2, MAX_ATTEN)
    v_gain = -np.minimum(12.0 * (dEl / V_BW_FIXED) ** 2, MAX_ATTEN)
    fbr = np.where(np.abs(dAz) > 90.0, -FBR, 0.0)
    return pl + h_gain + v_gain + fbr


def rmse(params, pts, signed):
    r = predict(params, pts, signed) - pts[:, 2]
    return math.sqrt(float((r ** 2).mean()))


def huber_loss(params, pts, signed):
    err = predict(params, pts, signed) - pts[:, 2]
    ae = np.abs(err)
    return float(np.where(ae <= DELTA, 0.5 * err ** 2, DELTA * (ae - 0.5 * DELTA)).sum())


def predict_and_grad(params, pts, signed):
    """Huber loss and analytic gradient for hard-clip 8-parameter model."""
    bx, by, az, bw, tilt, h, n, p0 = params[:8]
    dx = pts[:, 0] - bx
    dy = pts[:, 1] - by
    d = np.maximum(np.hypot(dx, dy), 1.0)
    k = 180.0 / math.pi

    bearing = k * np.arctan2(dx, dy)
    dAz = (bearing - az + 180.0) % 360.0 - 180.0
    hdiff = h - UE_H
    elev = k * np.arctan2(hdiff, d)
    dEl = elev - tilt if signed else elev + tilt

    pl = p0 - 10.0 * n * np.log10(d)
    h_raw = 12.0 * (dAz / bw) ** 2
    h_gain = np.where(h_raw < MAX_ATTEN, -h_raw, -MAX_ATTEN)
    v_raw = 12.0 * (dEl / V_BW_FIXED) ** 2
    v_gain = np.where(v_raw < MAX_ATTEN, -v_raw, -MAX_ATTEN)
    fbr = np.where(np.abs(dAz) > 90.0, -FBR, 0.0)
    pred = pl + h_gain + v_gain + fbr

    err = pred - pts[:, 2]
    abs_e = np.abs(err)
    loss = np.where(abs_e <= DELTA, 0.5 * err ** 2, DELTA * (abs_e - 0.5 * DELTA)).sum()
    de = np.where(abs_e <= DELTA, err, DELTA * np.sign(err))

    d2 = np.maximum(dx ** 2 + dy ** 2, 1.0)
    dbear_bx = -dy * k / d2
    dbear_by = dx * k / d2
    delev_h = d * k / (d2 + hdiff ** 2)
    delev_d = -hdiff * k / (d2 + hdiff ** 2)
    ddist_bx = -dx / d
    ddist_by = -dy / d
    delev_bx = delev_d * ddist_bx
    delev_by = delev_d * ddist_by

    act_h = h_raw < MAX_ATTEN
    dh_ddAz = np.where(act_h, -24.0 * dAz / bw ** 2, 0.0)
    dh_bx = dh_ddAz * dbear_bx
    dh_by = dh_ddAz * dbear_by
    dh_az = np.where(act_h, 24.0 * dAz / bw ** 2, 0.0)
    dh_bw = np.where(act_h, 24.0 * dAz ** 2 / bw ** 3, 0.0)

    act_v = v_raw < MAX_ATTEN
    dv_ddEl = np.where(act_v, -24.0 * dEl / V_BW_FIXED ** 2, 0.0)
    dv_bx = dv_ddEl * delev_bx
    dv_by = dv_ddEl * delev_by
    dv_tilt = -dv_ddEl if signed else dv_ddEl
    dv_h = dv_ddEl * delev_h

    dpl_d = -10.0 * n / (d * math.log(10.0))
    dpl_bx = dpl_d * ddist_bx
    dpl_by = dpl_d * ddist_by
    dpl_n = -10.0 * np.log10(d)

    grad = np.array([
        (de * (dpl_bx + dh_bx + dv_bx)).sum(),
        (de * (dpl_by + dh_by + dv_by)).sum(),
        (de * dh_az).sum(),
        (de * dh_bw).sum(),
        (de * dv_tilt).sum(),
        (de * dv_h).sum(),
        (de * dpl_n).sum(),
        de.sum(),
    ])
    return float(loss), grad


def kotlin_initial_guesses(pts):
    weights = 10.0 ** (pts[:, 2] / 10.0)
    wsum = weights.sum()
    wx = float((pts[:, 0] * weights).sum() / wsum)
    wy = float((pts[:, 1] * weights).sum() / wsum)

    def guess_az(x0, y0):
        i = int(np.argmin(pts[:, 2]))
        return math.degrees(math.atan2(pts[i, 0] - x0, pts[i, 1] - y0))

    imax = int(np.argmax(pts[:, 2]))
    cx = float((pts[:, 0].min() + pts[:, 0].max()) / 2.0)
    cy = float((pts[:, 1].min() + pts[:, 1].max()) / 2.0)
    iw = 1.0 / (np.hypot(pts[:, 0] - wx, pts[:, 1] - wy) + 1.0)
    ix = float((pts[:, 0] * iw).sum() / iw.sum())
    iy = float((pts[:, 1] * iw).sum() / iw.sum())

    out = []
    for x, y in [(wx, wy), (float(pts[imax, 0]), float(pts[imax, 1])), (cx, cy), (ix, iy)]:
        out.append(np.array([x, y, guess_az(x, y), 65.0, 6.0, 30.0, 3.0, -40.0]))
    return out


def box_bounds(pts):
    return np.array([pts[:, 0].min() - 500.0, pts[:, 1].min() - 500.0,
                     0.0, 30.0, 0.0, 5.0, 1.5, -80.0]), np.array(
                    [pts[:, 0].max() + 500.0, pts[:, 1].max() + 500.0,
                     360.0, 120.0, 15.0, 50.0, 5.0, -20.0])


def estimate_scaled(pts, signed):
    """Unit-box L-BFGS-B; returns (best_by_Huber, best_by_RMSE, n_converged_starts)."""
    lo, hi = box_bounds(pts)
    span = hi - lo
    cands, converged = [], 0
    for p0 in kotlin_initial_guesses(pts):
        u0 = np.clip((p0 - lo) / span, 0.0, 1.0)

        def f(u):
            l, g = predict_and_grad(lo + u * span, pts, signed)
            return l, g * span

        r = minimize(f, u0, method='L-BFGS-B', bounds=[(0.0, 1.0)] * 8, jac=True,
                     options={'maxiter': 1000, 'maxls': 50, 'ftol': 1e-12, 'gtol': 1e-8})
        if r.success:
            converged += 1
        p = lo + r.x * span
        cands.append((huber_loss(p, pts, signed), rmse(p, pts, signed), p))
    best_h = min(cands, key=lambda t: t[0])[2]
    best_r = min(cands, key=lambda t: t[1])[2]
    return best_h, best_r, converged


def compute_loss_only(pts, params, signed):
    return huber_loss(params, pts, signed)


def optimize_kt(points, init_params, signed):
    lo, hi = box_bounds(points)
    params = init_params.copy()
    best_loss = float('inf')
    best_params = params.copy()
    conv = False
    for _ in range(500):
        loss, grad = predict_and_grad(params, points, signed)
        if loss < best_loss:
            best_loss = loss
            best_params = params.copy()
        pg = np.where(((params <= lo) & (grad > 0)) | ((params >= hi) & (grad < 0)), 0.0, grad)
        if math.sqrt(float((pg ** 2).sum())) < 1e-6:
            conv = True
            break
        alpha = 1.0
        direction = -grad
        dir_deriv = float(np.dot(grad, direction))
        found = False
        for _ls in range(20):
            trial = np.clip(params + alpha * direction, lo, hi)
            total_iter_loss = compute_loss_only(points, trial, signed)
            if total_iter_loss <= loss + 1e-4 * alpha * dir_deriv:
                params = trial
                found = True
                break
            alpha *= 0.5
        if not found:
            params = np.clip(params - 0.001 * grad, lo, hi)
    return best_params, best_loss, conv


def estimate_kt(pts, signed):
    best, best_score, conv_cnt = None, float('inf'), 0
    for init in kotlin_initial_guesses(pts):
        p, loss, conv = optimize_kt(pts, init, signed)
        if conv:
            conv_cnt += 1
        score = math.sqrt(loss / len(pts))
        if score < best_score:
            best_score, best = score, p
    return best, conv_cnt


def estimate_legacy_lbfgsb(pts, signed):
    best, best_r = None, float('inf')
    for p0 in initial_guesses(pts, adaptive=False):
        r = minimize(predict_and_grad, p0, args=(pts, signed), jac=True,
                     method='L-BFGS-B', bounds=bounds_for(pts, False),
                     options={'maxiter': 500})
        cur = rmse(r.x, pts, signed)
        if cur < best_r:
            best_r, best = cur, r.x
    return best, 0


def self_check():
    from opt_common import predict_and_grad_w
    rng = np.random.default_rng(20261229)
    pts = np.column_stack([
        rng.uniform(-800, 800, 200),
        rng.uniform(-800, 800, 200),
        rng.uniform(-115, -70, 200),
    ])
    max_base_diff = 0.0
    for _ in range(10):
        p = np.array([rng.uniform(-100, 100), rng.uniform(-100, 100),
                      rng.uniform(0, 360), rng.uniform(35, 115),
                      rng.uniform(0.5, 14), rng.uniform(6, 48),
                      rng.uniform(1.6, 4.8), rng.uniform(-70, -30)])
        l0, g0 = predict_and_grad(p, pts, False)
        l1, g1 = predict_and_grad_w(p, pts, np.ones(len(pts)))
        max_base_diff = max(max_base_diff, abs(l0 - l1), float(np.max(np.abs(g0 - g1))))
    assert max_base_diff < 1e-6, f'baseline mismatch vs opt_common: {max_base_diff}'

    direction = np.array([1.0, -0.7, 0.02, -0.03, 0.02, -0.03, 0.002, 0.01])
    eps = 1e-4

    def kink_signature(q):
        d = np.hypot(pts[:, 0] - q[0], pts[:, 1] - q[1])
        dAz = (np.degrees(np.arctan2(pts[:, 0] - q[0], pts[:, 1] - q[1])) - q[2] + 180.0) % 360.0 - 180.0
        h_raw = 12.0 * (dAz / q[3]) ** 2
        v_raw = 12.0 * ((np.degrees(np.arctan2(q[5] - UE_H, np.maximum(d, 1.0))) - q[4]) / V_BW_FIXED) ** 2
        return (tuple(h_raw < MAX_ATTEN), tuple(v_raw < MAX_ATTEN), tuple(np.abs(dAz) > 90.0))

    worst_rel = 0.0
    tested = 0
    attempts = 0
    while tested < 40 and attempts < 10000:
        attempts += 1
        p = np.array([rng.uniform(-50, 50), rng.uniform(-50, 50),
                      rng.uniform(0, 360), rng.uniform(40, 110),
                      rng.uniform(1, 14), rng.uniform(8, 45),
                      rng.uniform(2, 4), rng.uniform(-60, -35)])
        lo, hi = box_bounds(pts)
        if np.any(p - eps * np.abs(direction) <= lo) or np.any(p + eps * np.abs(direction) >= hi):
            continue
        dAz0 = (np.degrees(np.arctan2(pts[:, 0] - p[0], pts[:, 1] - p[1])) - p[2] + 180.0) % 360.0 - 180.0
        if (kink_signature(p) != kink_signature(p + eps * direction) or
                kink_signature(p) != kink_signature(p - eps * direction) or
                np.min(np.abs(np.abs(dAz0) - 180.0)) < 1e-3 or
                np.min(np.hypot(pts[:, 0] - p[0], pts[:, 1] - p[1])) < 5.0):
            continue
        _, gp = predict_and_grad(p, pts, True)
        lp = predict(p + eps * direction, pts, True) - pts[:, 2]
        lm = predict(p - eps * direction, pts, True) - pts[:, 2]
        lps = float(np.where(np.abs(lp) <= DELTA, 0.5 * lp ** 2, DELTA * (np.abs(lp) - 0.5 * DELTA)).sum())
        lms = float(np.where(np.abs(lm) <= DELTA, 0.5 * lm ** 2, DELTA * (np.abs(lm) - 0.5 * DELTA)).sum())
        fd = (lps - lms) / (2 * eps)
        an = float(np.dot(gp, direction))
        worst_rel = max(worst_rel, abs(fd - an) / max(1.0, abs(fd), abs(an)))
        tested += 1
    assert tested == 40 and worst_rel < 1e-4, f'gradient check failed: tested={tested}, rel={worst_rel}'
    print(f'[self-check] M0 matches opt_common (max diff {max_base_diff:.2e}); '
          f'M1 analytic grad vs finite diff max rel err = {worst_rel:.2e}', flush=True)


def load_cohorts():
    conn = sqlite3.connect(DB)
    df = pd.read_sql(
        "SELECT session_id, eci, timestamp, latitude, longitude, rsrp, altitude "
        "FROM measurements WHERE session_id BETWEEN 2 AND ? "
        "AND eci > 0 AND gps_accuracy > 0 AND gps_accuracy < ? AND rsrp != ? "
        "ORDER BY session_id, timestamp",
        conn, params=(MAX_SESSION_ID, MAX_GPS_ACC, RSRP_INVALID))
    conn.close()

    flat_sids = []
    for sid, gs in df.groupby('session_id'):
        alts = gs['altitude'].values
        alts = alts[alts != 0.0]
        if len(alts) >= 20 and float(np.percentile(alts, 95) - np.percentile(alts, 5)) <= MAX_ROUTE_ALT_SPAN:
            flat_sids.append(int(sid))
    flat_df = df[df.session_id.isin(flat_sids)]

    per_route = []
    for (sid, eci), g in flat_df.groupby(['session_id', 'eci']):
        if len(g) < MIN_PTS:
            continue
        per_route.append(_make_group(int(sid), int(eci), g, 'per_route'))

    pooled = []
    for eci, g in flat_df.groupby('eci'):
        if len(g) < MIN_PTS:
            continue
        g = g.sort_values('timestamp').reset_index(drop=True)
        sid0 = int(g.session_id.iloc[0])
        pooled.append(_make_group(sid0, int(eci), g, 'pooled'))
    return flat_sids, per_route, pooled


def _make_group(sid, eci, g, kind):
    g = g.sort_values('timestamp').reset_index(drop=True)
    lat0, lng0 = float(g['latitude'].iloc[0]), float(g['longitude'].iloc[0])
    east = (g['longitude'] - lng0) * math.pi / 180.0 * EARTH_R * math.cos(math.radians(lat0))
    north = (g['latitude'] - lat0) * math.pi / 180.0 * EARTH_R
    pts = np.column_stack([east.values, north.values, g['rsrp'].values.astype(float)])
    alts = g['altitude'].values
    alts = alts[alts != 0.0]
    gspan = float(np.percentile(alts, 95) - np.percentile(alts, 5)) if len(alts) >= 10 else float('nan')
    return dict(kind=kind, session_id=sid, eci=eci, n=len(g), pts=pts, lat0=lat0, lng0=lng0,
                alt_span=gspan)


def angular_coverage_deg(pts, bx, by):
    ang = np.sort((np.degrees(np.arctan2(pts[:, 0] - bx, pts[:, 1] - by)) + 360.0) % 360.0)
    if len(ang) < 2:
        return 0.0
    gaps = np.diff(np.concatenate([ang, [ang[0] + 360.0]]))
    return float(360.0 - gaps.max())


def _fit_metrics(fit_full, fit_even, fit_odd, signed, pts):
    rm_full = rmse(fit_full, pts, signed)
    cv_eo = rmse(fit_even, pts[1::2], signed)
    cv_oe = rmse(fit_odd, pts[0::2], signed)
    return dict(_pf=fit_full, rmse=rm_full, cv=0.5 * (cv_eo + cv_oe),
                pos_stab=math.hypot(fit_even[0] - fit_odd[0], fit_even[1] - fit_odd[1]),
                az_stab=abs((fit_even[2] - fit_odd[2] + 180.0) % 360.0 - 180.0))


def _eval_one_method(pts, method):
    out = {}
    for tag, signed in [('0', False), ('1', True)]:
        if method == 'scaled':
            f, f_r, c_full = estimate_scaled(pts, signed)
            fe, _, _ = estimate_scaled(pts[0::2], signed)
            fo, _, _ = estimate_scaled(pts[1::2], signed)
            extra = dict(conv_starts_full=c_full,
                         sel_diff_m=math.hypot(f[0] - f_r[0], f[1] - f_r[1]))
        elif method == 'kt':
            f, c_full = estimate_kt(pts, signed)
            fe, _ = estimate_kt(pts[0::2], signed)
            fo, _ = estimate_kt(pts[1::2], signed)
            extra = dict(conv_starts_full=c_full, sel_diff_m=0.0)
        else:
            f, c_full = estimate_legacy_lbfgsb(pts, signed)
            fe, _ = estimate_legacy_lbfgsb(pts[0::2], signed)
            fo, _ = estimate_legacy_lbfgsb(pts[1::2], signed)
            extra = dict(conv_starts_full=c_full, sel_diff_m=0.0)
        m = _fit_metrics(f, fe, fo, signed, pts)
        m.update(extra)
        out[tag] = m
    return out


def eval_cell(task):
    t0 = time.time()
    cell, method = task
    pts = cell['pts']
    r = _eval_one_method(pts, method)
    r0, r1 = r['0'], r['1']
    p0, p1 = r0, r1
    # Reconstruct full params via last returned arrays stored on dicts
    row = dict(kind=cell['kind'], method=method, session_id=cell['session_id'], eci=cell['eci'],
               n=cell['n'], alt_span=round(cell['alt_span'], 1))
    for tag in ('0', '1'):
        pf = r[tag]['_pf']
        for k in ('rmse', 'cv', 'pos_stab', 'az_stab', 'conv_starts_full', 'sel_diff_m'):
            row[f'{k}{tag}'] = r[tag][k]
        row[f'tilt{tag}'] = pf[4]
        row[f'h{tag}'] = pf[5]
        row[f'az{tag}'] = pf[2] % 360.0
        row[f'bw{tag}'] = pf[3]
        row[f'n_exp{tag}'] = pf[6]
        row[f'x{tag}'] = pf[0]
        row[f'y{tag}'] = pf[1]
        row[f'cov{tag}'] = angular_coverage_deg(pts, pf[0], pf[1])
    row['pos_shift_m'] = math.hypot(row['x0'] - row['x1'], row['y0'] - row['y1'])
    row['az_shift_deg'] = abs((row['az0'] - row['az1'] + 180.0) % 360.0 - 180.0)
    row['sec'] = round(time.time() - t0, 1)
    return row


def _stats_block(df, label):
    n = len(df)
    print(f'\n--- {label} (cells={n}, total pts={int(df.n.sum()) if n else 0}) ---')
    if n < 5:
        print('  (样本过少，不做统计)')
        return

    def line(name, c0, c1):
        v0, v1 = df[c0].values, df[c1].values
        wins = int((v1 < v0 - 1e-9).sum())
        ties = int((np.abs(v1 - v0) <= 1e-9).sum())
        losses = int((v1 > v0 + 1e-9).sum())
        try:
            pval = wilcoxon(v0, v1).pvalue if np.any(np.abs(v1 - v0) > 1e-9) else 1.0
        except Exception:
            pval = float('nan')
        print(f'  {name:24s}: mean {v0.mean():7.2f} -> {v1.mean():7.2f} | '
              f'median {np.median(v0):6.2f} -> {np.median(v1):6.2f} | '
              f'M1 win/tie/loss {wins}/{ties}/{losses} (wilcoxon p={pval:.3f})')

    line('in-sample RMSE (dB)', 'rmse0', 'rmse1')
    line('split-half CV RMSE', 'cv0', 'cv1')
    line('half-fit pos diff (m)', 'pos_stab0', 'pos_stab1')
    line('half-fit az diff (deg)', 'az_stab0', 'az_stab1')
    line('cov around est BS (deg)', 'cov0', 'cov1')

    t0, t1 = df.tilt0.values, df.tilt1.values
    h0, h1 = df.h0.values, df.h1.values
    print(f'  tilt <= 0.05 deg         : {int((t0 <= 0.05).sum())}/{n} ({100*(t0<=0.05).mean():.0f}%) -> '
          f'{int((t1 <= 0.05).sum())}/{n} ({100*(t1<=0.05).mean():.0f}%)')
    print(f'  tilt >= 14.95 deg        : {int((t0 >= 14.95).sum())}/{n} ({100*(t0>=14.95).mean():.0f}%) -> '
          f'{int((t1 >= 14.95).sum())}/{n} ({100*(t1>=14.95).mean():.0f}%)')
    print(f'  height <= 5.1 m          : {int((h0 <= 5.1).sum())}/{n} ({100*(h0<=5.1).mean():.0f}%) -> '
          f'{int((h1 <= 5.1).sum())}/{n} ({100*(h1<=5.1).mean():.0f}%)')
    print(f'  height >= 49.9 m         : {int((h0 >= 49.9).sum())}/{n} -> {int((h1 >= 49.9).sum())}/{n}')
    print(f'  tilt median [IQR]        : {np.median(t0):.2f} [{np.percentile(t0,25):.2f}, {np.percentile(t0,75):.2f}] -> '
          f'{np.median(t1):.2f} [{np.percentile(t1,25):.2f}, {np.percentile(t1,75):.2f}]')
    print(f'  height median [IQR]      : {np.median(h0):.1f} [{np.percentile(h0,25):.1f}, {np.percentile(h0,75):.1f}] -> '
          f'{np.median(h1):.1f} [{np.percentile(h1,25):.1f}, {np.percentile(h1,75):.1f}]')
    print(f'  full-fit pos shift M0->M1 : mean {df.pos_shift_m.mean():.1f}m, median {df.pos_shift_m.median():.1f}m, '
          f'p90 {np.percentile(df.pos_shift_m,90):.1f}m, max {df.pos_shift_m.max():.1f}m')


def wgs84_to_gcj02(lat, lng):
    a, ee, pi = 6378245.0, 0.00669342162296594323, math.pi

    def tlat(x, y):
        r = -100.0 + 2*x + 3*y + 0.2*y*y + 0.1*x*y + 0.2*math.sqrt(abs(x))
        r += (20*math.sin(6*x*pi) + 20*math.sin(2*x*pi)) * 2/3
        r += (20*math.sin(y*pi) + 40*math.sin(y/3*pi)) * 2/3
        r += (160*math.sin(y/12*pi) + 320*math.sin(y*pi/30)) * 2/3
        return r

    def tlng(x, y):
        r = 300.0 + x + 2*y + 0.1*x*x + 0.1*x*y + 0.1*math.sqrt(abs(x))
        r += (20*math.sin(6*x*pi) + 20*math.sin(2*x*pi)) * 2/3
        r += (20*math.sin(x*pi) + 40*math.sin(x/3*pi)) * 2/3
        r += (150*math.sin(x/12*pi) + 300*math.sin(x/30*pi)) * 2/3
        return r

    dlat, dlng = tlat(lng-105.0, lat-35.0), tlng(lng-105.0, lat-35.0)
    radlat = lat/180*pi
    magic = 1 - ee*math.sin(radlat)**2
    sq = math.sqrt(magic)
    dlat = dlat*180/((a*(1-ee))/(magic*sq)*pi)
    dlng = dlng*180/(a/sq*math.cos(radlat)*pi)
    return lat+dlat, lng+dlng


def enu_to_ll(x, y, lat0, lng0):
    lat = lat0 + y / EARTH_R * 180.0 / math.pi
    lng = lng0 + x / (EARTH_R * math.cos(math.radians(lat0))) * 180.0 / math.pi
    return lat, lng


def sector_ll(cx, cy, az_deg, bw_deg, radius, lat0, lng0, steps=40):
    half = math.radians(bw_deg / 2.0)
    start = math.radians(az_deg) - half
    angs = start + 2 * half * np.linspace(0, 1, steps)
    xs = cx + radius * np.sin(angs)
    ys = cy + radius * np.cos(angs)
    lats, lngs = [], []
    for x, y in [(cx, cy)] + list(zip(xs, ys)) + [(cx, cy)]:
        la, ln = enu_to_ll(x, y, lat0, lng0)
        lats.append(la)
        lngs.append(ln)
    return np.array(lngs), np.array(lats)


def sector_radius(p, pts):
    d = np.hypot(pts[:, 0] - p[0], pts[:, 1] - p[1])
    az = (np.degrees(np.arctan2(pts[:, 0] - p[0], pts[:, 1] - p[1])) + 360) % 360
    daz = np.abs((az - p[2] + 180) % 360 - 180)
    main = d[daz <= p[3] / 2]
    base = np.percentile(main if len(main) else d, 90)
    return float(np.clip(base * 1.2, 100, 2000))


def make_summary_plot(df, cohort_label, out_name):
    import matplotlib.pyplot as plt
    plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei', 'DejaVu Sans']
    plt.rcParams['axes.unicode_minus'] = False

    fig, axes = plt.subplots(2, 2, figsize=(13, 11))
    c, m = '#C5504B', '#1E88E5'

    ax = axes[0, 0]
    lim = max(df.cv0.max(), df.cv1.max()) * 1.05
    ax.plot([0, lim], [0, lim], 'k--', lw=1)
    ax.scatter(df.cv0, df.cv1, c=df.n, cmap='viridis', s=45, edgecolor='k', linewidth=0.4)
    ax.set_xlim(0, lim); ax.set_ylim(0, lim)
    ax.set_xlabel('M0 (现模型 elev+tilt) CV RMSE (dB)')
    ax.set_ylabel('M1 (修正 elev-tilt) CV RMSE (dB)')
    ax.set_title('交叉验证 RMSE：对角线下方 = M1 更好')

    ax = axes[0, 1]
    lim = max(1.0, np.percentile(np.concatenate([df.pos_stab0, df.pos_stab1]), 90) * 1.15)
    ax.plot([0, lim], [0, lim], 'k--', lw=1)
    ax.scatter(np.minimum(df.pos_stab0, lim), np.minimum(df.pos_stab1, lim), color=m, alpha=0.75, s=45)
    ax.set_xlim(0, lim); ax.set_ylim(0, lim)
    ax.set_xlabel('M0 半折位置差 pos_stab (m)')
    ax.set_ylabel('M1 半折位置差 pos_stab (m)')
    ax.set_title('半折位置稳定性（超90分位截断显示）')

    ax = axes[1, 0]
    bins = np.linspace(0, 15, 16)
    ax.hist(df.tilt0, bins=bins, alpha=0.55, color=c, label=f'M0 (中位 {df.tilt0.median():.2f}°)')
    ax.hist(df.tilt1, bins=bins, alpha=0.55, color=m, label=f'M1 (中位 {df.tilt1.median():.2f}°)')
    ax.set_xlabel('拟合下倾角 tilt (°)')
    ax.set_ylabel('小区数')
    ax.set_title('下倾角分布')
    ax.legend()

    ax = axes[1, 1]
    bins = np.linspace(5, 50, 19)
    ax.hist(df.h0, bins=bins, alpha=0.55, color=c, label=f'M0 (中位 {df.h0.median():.1f}m)')
    ax.hist(df.h1, bins=bins, alpha=0.55, color=m, label=f'M1 (中位 {df.h1.median():.1f}m)')
    ax.set_xlabel('拟合挂高 bsHeight (m)')
    ax.set_ylabel('小区数')
    ax.set_title('挂高分布')
    ax.legend()

    fig.suptitle(f'早期平地路线 8 参数垂直符号 A/B（{cohort_label}，硬截断 A）', fontsize=14)
    plt.tight_layout()
    out = OUT / out_name
    fig.savefig(out, dpi=150, bbox_inches='tight')
    plt.close(fig)
    print('saved', out, flush=True)


def make_map_plots(cells, df, tag_prefix):
    try:
        import matplotlib.pyplot as plt
        import contextily as ctx
    except Exception as e:
        print('skip map plots:', e, flush=True)
        return

    plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei', 'DejaVu Sans']
    plt.rcParams['axes.unicode_minus'] = False

    groups_spec = [
        ('CV改善最大', (df.cv0 - df.cv1).sort_values(ascending=False).index.tolist(), 2),
        ('半折稳定性改善最大', (df.pos_stab0 - df.pos_stab1).sort_values(ascending=False).index.tolist(), 2),
        ('半折稳定性变差(反例)', (df.pos_stab1 - df.pos_stab0).sort_values(ascending=False).index.tolist(), 2),
        ('位置移动最大', df.sort_values('pos_shift_m', ascending=False).index.tolist(), 4),
    ]
    picks = []
    for label_tag, idxs, quota in groups_spec:
        added = 0
        for i in idxs:
            row = df.loc[i]
            key = (int(row.session_id), int(row.eci))
            if key not in [p[0] for p in picks]:
                picks.append((key, label_tag))
                added += 1
                if added >= quota:
                    break
    extra_idxs = df.sort_values('pos_shift_m', ascending=False).index.tolist()
    for i in extra_idxs:
        if len(picks) >= 8:
            break
        row = df.loc[i]
        key = (int(row.session_id), int(row.eci))
        if key not in [p[0] for p in picks]:
            picks.append((key, '位置移动较大'))

    cell_lookup = {(c['session_id'], c['eci']): c for c in cells}
    for page, chunk in enumerate([picks[:4], picks[4:]], start=1):
        if not chunk:
            continue
        fig, axes = plt.subplots(2, 2, figsize=(16, 15))
        for ax, ((sid, eci), label_tag) in zip(axes.flat, chunk):
            r = df[(df.session_id == sid) & (df.eci == eci)].iloc[0]
            c = cell_lookup[(sid, eci)]
            pts, lat0, lng0 = c['pts'], c['lat0'], c['lng0']
            pa = np.array([r.x0, r.y0, r.az0, r.bw0, r.tilt0, r.h0, r.n_exp0, -50.0])
            pb = np.array([r.x1, r.y1, r.az1, r.bw1, r.tilt1, r.h1, r.n_exp1, -50.0])

            lat_p, lng_p = enu_to_ll(pts[:, 0], pts[:, 1], lat0, lng0)
            conv = np.array([wgs84_to_gcj02(la, ln) for la, ln in zip(lat_p, lng_p)])
            ax.scatter(conv[:, 1], conv[:, 0], c=pts[:, 2], cmap='RdYlGn', s=14, alpha=0.85,
                       edgecolor='none', zorder=4)

            for p, color, label in [
                (pa, '#C5504B', f'M0 原模型 (CV {r.cv0:.2f}, 半折差 {r.pos_stab0:.0f}m)'),
                (pb, '#1E88E5', f'M1 符号修正 (CV {r.cv1:.2f}, 半折差 {r.pos_stab1:.0f}m)'),
            ]:
                rad = sector_radius(p, pts)
                sx, sy = sector_ll(p[0], p[1], p[2], p[3], rad, lat0, lng0)
                conv_s = np.array([wgs84_to_gcj02(la, ln) for la, ln in zip(sy, sx)])
                ax.fill(conv_s[:, 1], conv_s[:, 0], color=color, alpha=0.13, zorder=2)
                ax.plot(conv_s[:, 1], conv_s[:, 0], color=color, lw=1.4, alpha=0.8, zorder=3)
                lat_s, lng_s = enu_to_ll(p[0], p[1], lat0, lng0)
                gs_lat, gs_lng = wgs84_to_gcj02(lat_s, lng_s)
                ax.scatter(gs_lng, gs_lat, marker='*', s=480, color=color,
                           edgecolor='k', linewidth=1.2, zorder=6, label=label)

            la0_, ln0_ = enu_to_ll(pa[0], pa[1], lat0, lng0)
            la1_, ln1_ = enu_to_ll(pb[0], pb[1], lat0, lng0)
            ga = wgs84_to_gcj02(la0_, ln0_)
            gb = wgs84_to_gcj02(la1_, ln1_)
            ax.plot([ga[1], gb[1]], [ga[0], gb[0]], 'k--', lw=1.5, alpha=0.6, zorder=5)

            ax.set_title(
                f'{label_tag} | ECI {eci} (n={int(r.n)}, 估计点视角覆盖 M0 {r.cov0:.0f}° / M1 {r.cov1:.0f}°)\n'
                f'M0: 方位 {r.az0:.0f}° tilt {r.tilt0:.1f}° h {r.h0:.1f}m | '
                f'M1: 方位 {r.az1:.0f}° tilt {r.tilt1:.1f}° h {r.h1:.1f}m\n'
                f'两星相距 {r.pos_shift_m:.0f} m，点色=RSRP (绿强红弱)', fontsize=10)
            ax.legend(loc='upper right', fontsize=9)
            try:
                ctx.add_basemap(ax, crs='EPSG:4326', source=GAODE_TILES, zoom=16)
            except Exception as e:
                print(f'basemap failed for {sid}/{eci}: {e}', flush=True)
                ax.set_aspect('equal', adjustable='datalim')
                ax.grid(alpha=0.3)

        fig.suptitle(f'早期平地路线（{tag_prefix}）：M0 原公式 (红) vs M1 垂直符号修正 (蓝) — 高德底图', fontsize=14)
        plt.tight_layout()
        out = OUT / f'opt5_vertical_sign_map_{tag_prefix}_{page}.png'
        fig.savefig(out, dpi=150, bbox_inches='tight')
        plt.close(fig)
        print('saved', out, flush=True)


def run_method(cells, method, workers):
    t0 = time.time()
    rows = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(eval_cell, (c, method)) for c in cells]
        for fut in as_completed(futs):
            rows.append(fut.result())
            if len(rows) % 10 == 0 or len(rows) == len(cells):
                print(f'  [{method}] {len(rows)}/{len(cells)} done ({time.time()-t0:.1f}s)', flush=True)
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--skip-maps', action='store_true')
    parser.add_argument('--methods', default='scaled,kt', help='comma-separated: scaled,kt,legacy')
    parser.add_argument('--reuse', action='store_true', help='reuse matching saved per-method CSVs')
    args = parser.parse_args()

    self_check()
    flat_sids, per_route, pooled = load_cohorts()
    print(f'Flat early sessions ({len(flat_sids)}): {flat_sids}', flush=True)
    print(f'per_route cohort: {len(per_route)} groups ({sum(c["n"] for c in per_route)} pts); '
          f'pooled cohort: {len(pooled)} groups ({sum(c["n"] for c in pooled)} pts)', flush=True)

    if args.limit > 0:
        per_route = per_route[:args.limit]
        pooled = pooled[:args.limit]

    workers = min(16, os.cpu_count() or 4)
    methods = args.methods.split(',')

    for cohort_name, cells in [('per_route', per_route), ('pooled', pooled)]:
        frames = []
        for method in methods:
            csv_path = OUT / f'opt5_vs_{method}_{cohort_name}.csv'
            loaded = None
            if args.reuse and args.limit == 0 and csv_path.exists():
                cand = pd.read_csv(csv_path)
                want_keys = {(c['session_id'], c['eci']) for c in cells}
                have_keys = set(zip(cand.session_id.astype(int), cand.eci.astype(int)))
                if len(cand) == len(cells) and want_keys == have_keys:
                    loaded = cand
                    print(f'Reusing {csv_path.name} ({len(loaded)} rows)', flush=True)
            if loaded is not None:
                frames.append(loaded)
                continue
            print(f'\nRunning {method} on {cohort_name} ({len(cells)} cells)...', flush=True)
            df = run_method(cells, method, workers)
            df.to_csv(csv_path, index=False, encoding='utf-8-sig')
            frames.append(df)

        for df in frames:
            m = df.method.iloc[0]
            title_m = {'scaled': '归一化 L-BFGS-B (收敛参照)', 'kt': 'App 原生投影梯度 (kt_pg)',
                       'legacy': '旧未归一化 L-BFGS-B'}[m]
            print(f'\n==================== {title_m} | {cohort_name} ====================')
            _stats_block(df, '全部样本')
            _stats_block(df[df.n >= 100], '密集子集 n >= 100')
            _stats_block(df[df[['cov0', 'cov1']].max(axis=1) >= 120], '估计点视角覆盖 >=120° 子集')
            if m == 'scaled':
                print(f'  选优敏感性 (min-Huber vs min-RMSE 位置差>10m 的占比): '
                      f'{(df.sel_diff_m0 > 10).mean()*100:.1f}% (median diff {df.sel_diff_m0.median():.1f}m)')
            make_summary_plot(df, f'{title_m} - {cohort_name}',
                              f'opt5_vs_summary_{m}_{cohort_name}.png')
            if not args.skip_maps and args.limit == 0 and m == 'scaled':
                make_map_plots(cells, df, cohort_name)

        if len(frames) >= 2 and {'scaled', 'kt'}.issubset({f.method.iloc[0] for f in frames}):
            s = next(f for f in frames if f.method.iloc[0] == 'scaled').set_index(['session_id', 'eci'])
            k = next(f for f in frames if f.method.iloc[0] == 'kt').set_index(['session_id', 'eci'])
            common = s.index.intersection(k.index)
            s, k = s.loc[common], k.loc[common]
            print(f'\n[Optimizer gap on {cohort_name}] (same model, App PG minus scaled-LBFGS-B true RMSE, dB):')
            print(f"  M0 in-sample RMSE gap: mean {(k.rmse0-s.rmse0).mean():.2f} dB, median {(k.rmse0-s.rmse0).median():.2f} dB")
            print(f"  M1 in-sample RMSE gap: mean {(k.rmse1-s.rmse1).mean():.2f} dB, median {(k.rmse1-s.rmse1).median():.2f} dB")


if __name__ == '__main__':
    main()
