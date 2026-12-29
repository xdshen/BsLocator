package com.example.bslocator.algorithm

import android.util.Log
import com.example.bslocator.data.Measurement
import kotlin.math.*

/**
 * Base station position and antenna pattern estimator.
 *
 * Estimation pipeline:
 * 1. GPS accuracy and invalid-signal filtering
 * 2. 3GPP TR 38.901 antenna pattern (vertical HPBW fixed at 10 deg, 30 dB floor)
 * 3. 8-parameter physical model with downward-look-angle minus downtilt convention
 *    (dEl = elevation - tilt, so boresight peaks at elevation = tilt)
 * 4. Huber robust loss (delta = 5 dB) with hand-derived analytical gradients
 * 5. Unit-box [0,1]^8 projected L-BFGS (m=10) with non-monotone line search to
 *    cross the discontinuous 25 dB front-to-back ratio step, plus safeguarded
 *    projected-gradient fallback
 * 6. 8 multi-starts (4 candidate positions x 2 initial azimuths), selecting by
 *    minimum Huber loss; reported rmse is the true residual RMSE at bestParams
 */
class BaseStationEstimator(
    private val patternCap: PatternCap = PatternCap.HARD_CLIP
) {

    /**
     * 方向图大角度衰减的处理方式：
     * HARD_CLIP   — 3GPP TR 38.901 原始模型 min[raw, 30dB]，整体更稳定（默认）
     * TANH_SMOOTH — 平滑饱和 −30·tanh(raw/30)，截断区保留梯度，近基站采样时更优
     */
    enum class PatternCap { HARD_CLIP, TANH_SMOOTH }

    data class EstimationResult(
        val bsLatitude: Double,
        val bsLongitude: Double,
        val azimuthDeg: Double,      // main lobe direction
        val beamwidthDeg: Double,    // 3dB horizontal beamwidth
        val tiltDeg: Double,         // electrical tilt
        val bsHeightM: Double,       // base station height (m)
        val pathLossExponent: Double,
        val referenceRssi: Double,   // RSSI at 1m
        val rmse: Double,            // true residual RMSE (dB) at bestParams
        val iterations: Int,         // outer L-BFGS iterations of winning run
        val eci: Long = -1L          // associated cell ECI (for display)
    )

    companion object {
        private const val TAG = "BsEstimator"
        private const val EARTH_RADIUS = 6371000.0  // meters
        private const val UE_HEIGHT = 1.5           // UE height (m)
        private const val HUBER_DELTA = 5.0         // Huber threshold (dB)
        internal const val MAX_GPS_ACCURACY = 15.0f  // GPS accuracy filter (m)
        private const val V_BEAMWIDTH = 10.0        // vertical 3dB beamwidth (deg)
        private const val MAX_ATTEN = 30.0          // 3GPP max attenuation (dB)
        private const val FBR = 25.0                // front-to-back ratio (dB)
        private const val MIN_MEASUREMENTS = 10

        private const val LBFGS_MAX_ITER = 400
        private const val LBFGS_MEMORY = 10
        private const val NONMONO_WINDOW = 5
        private const val LBFGS_PG_TOL = 1e-4
        private const val MAX_STAGNANT_ITER = 80
        private const val LINE_SEARCH_MAX = 20
        private const val MIN_INIT_DIST_M = 15.0
    }

    /**
     * Main entry: estimate BS position and pattern from measurements.
     */
    fun estimate(measurements: List<Measurement>): EstimationResult? {
        val filtered = measurements.filter {
            it.gpsAccuracy < MAX_GPS_ACCURACY && Measurement.isSignalValid(it.rsrp)
        }
        if (filtered.size < MIN_MEASUREMENTS) {
            Log.w(TAG, "Need at least $MIN_MEASUREMENTS valid measurements, got ${filtered.size}")
            return null
        }
        Log.i(TAG, "Using ${filtered.size}/${measurements.size} measurements (accuracy < ${MAX_GPS_ACCURACY}m)")

        val origin = filtered[0]
        val localPoints = filtered.map { m ->
            LocalPoint(
                east = lngToEast(m.longitude, origin.longitude, origin.latitude),
                north = latToNorth(m.latitude, origin.latitude),
                rssi = m.rsrp.toDouble()
            )
        }

        val candidates = generateInitialGuesses(localPoints)
        Log.d(TAG, "Multi-start: evaluating ${candidates.size} candidates")

        var bestResult: OptResult? = null
        var bestHuberLoss = Double.MAX_VALUE

        for ((idx, initParams) in candidates.withIndex()) {
            val result = optimize(localPoints, initParams)
            Log.d(TAG, "Candidate $idx: RMSE=${result.rmse.format(2)} dB, Huber=${result.huberLoss.format(1)}, " +
                    "pos=(${result.x.format(1)}, ${result.y.format(1)}), " +
                    "az=${result.azimuth.format(1)}°, h=${result.bsHeight.format(1)}m, it=${result.iterations}")
            if (result.huberLoss < bestHuberLoss) {
                bestHuberLoss = result.huberLoss
                bestResult = result
            }
        }

        val best = bestResult ?: return null
        Log.i(TAG, "Best result: RMSE=${best.rmse.format(2)} dB (true RMSE), Huber=${best.huberLoss.format(1)} " +
                "after ${best.iterations} outer iterations (8 starts)")

        val bsLat = origin.latitude + northToLat(best.y)
        val bsLng = origin.longitude + eastToLng(best.x, origin.latitude)

        return EstimationResult(
            bsLatitude = bsLat,
            bsLongitude = bsLng,
            azimuthDeg = normalizeAngle360(best.azimuth),
            beamwidthDeg = best.beamwidth.coerceIn(30.0, 120.0),
            tiltDeg = best.tilt.coerceIn(0.0, 15.0),
            bsHeightM = best.bsHeight.coerceIn(5.0, 50.0),
            pathLossExponent = best.n.coerceIn(1.5, 5.0),
            referenceRssi = best.p0.coerceIn(-80.0, -20.0),
            rmse = computeTrueRmse(localPoints, doubleArrayOf(
                best.x, best.y, best.azimuth, best.beamwidth, best.tilt, best.bsHeight, best.n, best.p0
            )),
            iterations = best.iterations
        )
    }

    /**
     * 8 initial guesses: 4 candidate positions (signal-weighted centroid, strongest point,
     * bounding-box center, inverse-distance weighted centroid), each with two initial
     * azimuths — original direction to weakest point and its 180° opposite.
     */
    private fun generateInitialGuesses(points: List<LocalPoint>): List<DoubleArray> {
        val baseGuesses = mutableListOf<DoubleArray>()

        val weights = points.map { dbToLinear(it.rssi) }
        val totalWeight = weights.sum()
        val wX = points.zip(weights) { p, w -> p.east * w }.sum() / totalWeight
        val wY = points.zip(weights) { p, w -> p.north * w }.sum() / totalWeight
        baseGuesses.add(buildParams(wX, wY, guessAzimuth(points, wX, wY)))

        val strongest = points.maxByOrNull { it.rssi } ?: points[0]
        baseGuesses.add(buildParams(strongest.east, strongest.north, guessAzimuth(points, strongest.east, strongest.north)))

        val minE = points.minOf { it.east }
        val maxE = points.maxOf { it.east }
        val minN = points.minOf { it.north }
        val maxN = points.maxOf { it.north }
        baseGuesses.add(buildParams((minE + maxE) / 2.0, (minN + maxN) / 2.0, guessAzimuth(points, (minE + maxE) / 2.0, (minN + maxN) / 2.0)))

        val invWeights = points.map { 1.0 / (distTo(it, wX, wY) + 1.0) }
        val invTotal = invWeights.sum()
        val invX = points.zip(invWeights) { p, w -> p.east * w }.sum() / invTotal
        val invY = points.zip(invWeights) { p, w -> p.north * w }.sum() / invTotal
        baseGuesses.add(buildParams(invX, invY, guessAzimuth(points, invX, invY)))

        val all = baseGuesses.toMutableList()
        for (p in baseGuesses) {
            val away = p.copyOf()
            away[2] = (p[2] + 180.0) % 360.0
            all.add(away)
        }
        return all
    }

    private fun buildParams(x: Double, y: Double, azimuth: Double): DoubleArray {
        return doubleArrayOf(x, y, azimuth, 65.0, 6.0, 30.0, 3.0, -40.0)
    }

    private fun distTo(p: LocalPoint, x: Double, y: Double): Double {
        val dx = p.east - x
        val dy = p.north - y
        return sqrt(dx * dx + dy * dy)
    }

    private fun guessAzimuth(points: List<LocalPoint>, fromX: Double, fromY: Double): Double {
        val weakest = points.minByOrNull { it.rssi } ?: return 0.0
        val dx = weakest.east - fromX
        val dy = weakest.north - fromY
        return Math.toDegrees(atan2(dx, dy))
    }

    /**
     * Projected L-BFGS on unit box u ∈ [0,1]^8 with non-monotone Armijo line search
     * (window M=5, evaluated on projected displacement) and projected-gradient fallback.
     * Returns the lowest-Huber-loss iterate seen during the run.
     */
    private fun optimize(points: List<LocalPoint>, initParams: DoubleArray): OptResult {
        val lower = doubleArrayOf(
            points.minOf { it.east } - 500,
            points.minOf { it.north } - 500,
            0.0, 30.0, 0.0, 5.0, 1.5, -80.0
        )
        val upper = doubleArrayOf(
            points.maxOf { it.east } + 500,
            points.maxOf { it.north } + 500,
            360.0, 120.0, 15.0, 50.0, 5.0, -20.0
        )
        val span = DoubleArray(8) { upper[it] - lower[it] }

        fun toTheta(u: DoubleArray): DoubleArray = DoubleArray(8) { lower[it] + u[it] * span[it] }

        fun evalGradU(u: DoubleArray): Pair<Double, DoubleArray> {
            val (loss, gradTheta) = computeLossAndGrad(points, toTheta(u))
            return loss to DoubleArray(8) { gradTheta[it] * span[it] }
        }

        val initAdj = nudgeInitPosition(points, initParams, lower, upper)
        var u = DoubleArray(8) { ((initAdj[it] - lower[it]) / span[it]).coerceIn(0.0, 1.0) }
        var (f, g) = evalGradU(u)
        val sHist = ArrayList<DoubleArray>()
        val yHist = ArrayList<DoubleArray>()
        val recent = ArrayList<Double>()
        recent.add(f)

        var bestF = f
        var bestU = u.copyOf()
        var lastBestIt = 0
        var outerIters = 0

        for (it in 0 until LBFGS_MAX_ITER) {
            outerIters = it + 1
            val atBoundOut = BooleanArray(8) { i ->
                (u[i] <= 0.0 && g[i] > 0.0) || (u[i] >= 1.0 && g[i] < 0.0)
            }
            val pg = DoubleArray(8) { i -> if (atBoundOut[i]) 0.0 else g[i] }
            if (sqrt(dot(pg, pg)) < LBFGS_PG_TOL) break

            var d = twoLoopDirection(pg, sHist, yHist)
            for (i in 0 until 8) if (atBoundOut[i]) d[i] = 0.0

            val gd = dot(g, d)
            if (d.any { !it.isFinite() } || gd >= -1e-12 * dot(pg, pg)) {
                sHist.clear()
                yHist.clear()
                d = DoubleArray(8) { -pg[it] }
            }

            var alpha = if (sHist.isNotEmpty()) 1.0
                        else minOf(1.0, 0.05 / maxOf(absMax(d), 1e-12))
            var fRef = f
            for (v in recent) if (v > fRef) fRef = v

            var accepted = false
            var uT = u.copyOf()
            var fT = f
            var gT = g

            for (_ls in 0 until LINE_SEARCH_MAX) {
                for (i in 0 until 8) uT[i] = (u[i] + alpha * d[i]).coerceIn(0.0, 1.0)
                val fTrial = computeLoss(points, toTheta(uT))
                var slope = 0.0
                for (i in 0 until 8) slope += g[i] * (uT[i] - u[i])

                if (fTrial <= fRef + 1e-4 * minOf(0.0, slope)) {
                    uT = uT.copyOf()
                    val fgT = evalGradU(uT)
                    fT = fgT.first
                    gT = fgT.second
                    accepted = true
                    break
                }
                alpha *= 0.5
            }

            if (!accepted) {
                val normInf = maxOf(absMax(pg), 1e-12)
                val uFb = DoubleArray(8) { i -> (u[i] - (0.005 / normInf) * pg[i]).coerceIn(0.0, 1.0) }
                val fFb = computeLoss(points, toTheta(uFb))
                if (fFb < f) {
                    sHist.clear()
                    yHist.clear()
                    u = uFb
                    val fgFb = evalGradU(u)
                    f = fgFb.first
                    g = fgFb.second
                    recent.add(f)
                    if (recent.size > NONMONO_WINDOW) recent.removeAt(0)
                    if (f < bestF - 1e-12) {
                        bestF = f
                        bestU = u.copyOf()
                        lastBestIt = it
                    }
                    continue
                } else {
                    break
                }
            }

            val s = DoubleArray(8) { i -> uT[i] - u[i] }
            val y = DoubleArray(8) { i -> gT[i] - g[i] }
            val sy = dot(s, y)
            if (sy > 1e-12 * sqrt(dot(s, s) * dot(y, y) + 1e-30)) {
                sHist.add(s)
                yHist.add(y)
                if (sHist.size > LBFGS_MEMORY) {
                    sHist.removeAt(0)
                    yHist.removeAt(0)
                }
            }

            u = uT
            f = fT
            g = gT
            recent.add(f)
            if (recent.size > NONMONO_WINDOW) recent.removeAt(0)
            if (f < bestF - 1e-12) {
                bestF = f
                bestU = u.copyOf()
                lastBestIt = it
            }
            if (it - lastBestIt > MAX_STAGNANT_ITER) break
        }

        val bestParams = toTheta(bestU)
        val finalLoss = computeLoss(points, bestParams)
        return OptResult(
            x = bestParams[0],
            y = bestParams[1],
            azimuth = bestParams[2],
            beamwidth = bestParams[3],
            tilt = bestParams[4],
            bsHeight = bestParams[5],
            n = bestParams[6],
            p0 = bestParams[7],
            huberLoss = finalLoss,
            rmse = computeTrueRmse(points, bestParams),
            iterations = outerIters
        )
    }

    private fun nudgeInitPosition(
        points: List<LocalPoint>,
        initParams: DoubleArray,
        lower: DoubleArray,
        upper: DoubleArray
    ): DoubleArray {
        val out = initParams.copyOf()
        for (_pass in 0 until 6) {
            var nearest: LocalPoint? = null
            var minD = Double.MAX_VALUE
            for (p in points) {
                val d = hypot(p.east - out[0], p.north - out[1])
                if (d < minD) {
                    minD = d
                    nearest = p
                }
            }
            if (nearest == null || minD >= MIN_INIT_DIST_M) break
            val p = nearest
            val ux = if (minD > 1e-9) (out[0] - p.east) / minD else 1.0
            val uy = if (minD > 1e-9) (out[1] - p.north) / minD else 0.0
            out[0] = (out[0] + ux * (MIN_INIT_DIST_M - minD + 1.0)).coerceIn(lower[0], upper[0])
            out[1] = (out[1] + uy * (MIN_INIT_DIST_M - minD + 1.0)).coerceIn(lower[1], upper[1])
        }
        return out
    }

    private fun twoLoopDirection(pg: DoubleArray, sHist: List<DoubleArray>, yHist: List<DoubleArray>): DoubleArray {
        val m = sHist.size
        val alphas = DoubleArray(m)
        val q = pg.copyOf()

        for (idx in m - 1 downTo 0) {
            val s = sHist[idx]
            val y = yHist[idx]
            val rho = 1.0 / dot(y, s)
            val a = rho * dot(s, q)
            alphas[idx] = a
            for (j in 0 until 8) q[j] -= a * y[j]
        }

        var gamma = 1.0
        if (m > 0) {
            val s = sHist[m - 1]
            val y = yHist[m - 1]
            gamma = (dot(s, y) / maxOf(dot(y, y), 1e-30)).coerceIn(1e-8, 1e8)
        }
        val r = DoubleArray(8) { gamma * q[it] }

        for (idx in 0 until m) {
            val s = sHist[idx]
            val y = yHist[idx]
            val rho = 1.0 / dot(y, s)
            val b = rho * dot(y, r)
            for (j in 0 until 8) r[j] += s[j] * (alphas[idx] - b)
        }
        return DoubleArray(8) { -r[it] }
    }

    private fun dot(a: DoubleArray, b: DoubleArray): Double {
        var s = 0.0
        for (i in a.indices) s += a[i] * b[i]
        return s
    }

    private fun absMax(a: DoubleArray): Double {
        var m = 0.0
        for (v in a) if (abs(v) > m) m = abs(v)
        return m
    }

    private fun predictedRssi(p: LocalPoint, params: DoubleArray): Double {
        val bsX = params[0]
        val bsY = params[1]
        val azimuth = params[2]
        val beamwidth = params[3]
        val tilt = params[4]
        val bsHeight = params[5]
        val n = params[6]
        val p0 = params[7]

        val dx = p.east - bsX
        val dy = p.north - bsY
        val dist = sqrt(dx * dx + dy * dy).coerceAtLeast(1.0)

        val pathLoss = p0 - 10.0 * n * log10(dist)
        val bearing = Math.toDegrees(atan2(dx, dy))
        val gain = antennaGain3GPP(bearing, azimuth, beamwidth, tilt, bsHeight, dist)
        return pathLoss + gain
    }

    private fun patternGain(raw: Double): Double {
        return when (patternCap) {
            PatternCap.HARD_CLIP -> if (raw < MAX_ATTEN) -raw else -MAX_ATTEN
            PatternCap.TANH_SMOOTH -> -MAX_ATTEN * tanh(raw / MAX_ATTEN)
        }
    }

    /**
     * Downward look angle from BS to UE: elevation = atan2(bsHeight - UE_H, dist).
     * Vertical offset from downtilted boresight is dEl = elevation - tilt,
     * so minimum attenuation (boresight) occurs where elevation == tilt.
     */
    private fun antennaGain3GPP(
        bearing: Double,
        azimuth: Double,
        beamwidth: Double,
        tilt: Double,
        bsHeight: Double,
        dist: Double
    ): Double {
        val dAz = normalizeAngle180(bearing - azimuth)
        val hGainRaw = 12.0 * (dAz / beamwidth).pow(2)
        val hGain = patternGain(hGainRaw)

        val hDiff = bsHeight - UE_HEIGHT
        val elevation = Math.toDegrees(atan2(hDiff, dist.coerceAtLeast(1.0)))
        val dEl = elevation - tilt
        val vGainRaw = 12.0 * (dEl / V_BEAMWIDTH).pow(2)
        val vGain = patternGain(vGainRaw)

        val fbr = if (abs(dAz) > 90.0) -FBR else 0.0
        return hGain + vGain + fbr
    }

    private fun computeLoss(points: List<LocalPoint>, params: DoubleArray): Double {
        var total = 0.0
        for (p in points) {
            val pred = predictedRssi(p, params)
            val error = pred - p.rssi
            total += huberLoss(error, HUBER_DELTA)
        }
        return total
    }

    private fun computeTrueRmse(points: List<LocalPoint>, params: DoubleArray): Double {
        var sumSq = 0.0
        for (p in points) {
            val error = predictedRssi(p, params) - p.rssi
            sumSq += error * error
        }
        return sqrt(sumSq / points.size)
    }

    /**
     * Analytical gradient of total Huber loss w.r.t. 8 parameters:
     * [bsX, bsY, azimuth, beamwidth, tilt, bsHeight, n, p0]
     */
    private fun computeLossAndGrad(points: List<LocalPoint>, params: DoubleArray): Pair<Double, DoubleArray> {
        val bsX = params[0]
        val bsY = params[1]
        val azimuth = params[2]
        val beamwidth = params[3]
        val tilt = params[4]
        val bsHeight = params[5]
        val n = params[6]
        val p0 = params[7]

        val grad = DoubleArray(8) { 0.0 }
        var totalLoss = 0.0

        for (p in points) {
            val dx = p.east - bsX
            val dy = p.north - bsY
            val distSq = dx * dx + dy * dy
            val distClampedSq = maxOf(distSq, 1.0)
            val dist = sqrt(distSq).coerceAtLeast(1.0)

            val bearing = Math.toDegrees(atan2(dx, dy))
            val dAz = normalizeAngle180(bearing - azimuth)
            val hDiff = bsHeight - UE_HEIGHT
            val elevation = Math.toDegrees(atan2(hDiff, dist.coerceAtLeast(1.0)))
            val dEl = elevation - tilt

            val pathLoss = p0 - 10.0 * n * log10(dist)
            val hGainRaw = 12.0 * (dAz / beamwidth).pow(2)
            val hGain = patternGain(hGainRaw)
            val vGainRaw = 12.0 * (dEl / V_BEAMWIDTH).pow(2)
            val vGain = patternGain(vGainRaw)
            val fbr = if (abs(dAz) > 90.0) -FBR else 0.0
            val gain = hGain + vGain + fbr
            val pred = pathLoss + gain

            val error = pred - p.rssi
            totalLoss += huberLoss(error, HUBER_DELTA)
            val de = huberDeriv(error, HUBER_DELTA)

            val invDist = 1.0 / dist
            val invDistSq = 1.0 / distClampedSq
            val degPerRad = 180.0 / PI
            val distGradScale = if (distSq > 1.0) 1.0 else 0.0

            val dbearing_dbsX = -dy * degPerRad * invDistSq
            val dbearing_dbsY = dx * degPerRad * invDistSq

            val ddAz_dazimuth = -1.0
            val delev_dh = dist * degPerRad / (dist * dist + hDiff * hDiff)
            val delev_ddist = -hDiff * degPerRad / (dist * dist + hDiff * hDiff)
            val ddist_dbsX = -dx * invDist * distGradScale
            val ddist_dbsY = -dy * invDist * distGradScale
            val delev_dbsX = delev_ddist * ddist_dbsX
            val delev_dbsY = delev_ddist * ddist_dbsY

            val hDGainDraw = when (patternCap) {
                PatternCap.HARD_CLIP -> if (hGainRaw < MAX_ATTEN) -1.0 else 0.0
                PatternCap.TANH_SMOOTH -> {
                    val t = tanh(hGainRaw / MAX_ATTEN)
                    -(1.0 - t * t)
                }
            }
            val vDGainDraw = when (patternCap) {
                PatternCap.HARD_CLIP -> if (vGainRaw < MAX_ATTEN) -1.0 else 0.0
                PatternCap.TANH_SMOOTH -> {
                    val t = tanh(vGainRaw / MAX_ATTEN)
                    -(1.0 - t * t)
                }
            }

            val dhGain_ddAz = hDGainDraw * 24.0 * dAz / (beamwidth * beamwidth)
            val dhGain_dbsX = dhGain_ddAz * dbearing_dbsX
            val dhGain_dbsY = dhGain_ddAz * dbearing_dbsY
            val dhGain_dazimuth = dhGain_ddAz * ddAz_dazimuth
            val dhGain_dbw = hDGainDraw * -24.0 * dAz * dAz / (beamwidth * beamwidth * beamwidth)

            val dvGain_ddEl = vDGainDraw * 24.0 * dEl / (V_BEAMWIDTH * V_BEAMWIDTH)
            val dvGain_dbsX = dvGain_ddEl * delev_dbsX
            val dvGain_dbsY = dvGain_ddEl * delev_dbsY
            val dvGain_dtilt = -dvGain_ddEl
            val dvGain_dh = dvGain_ddEl * delev_dh

            val dPL_ddist = -10.0 * n / (dist * ln(10.0))
            val dPL_dbsX = dPL_ddist * ddist_dbsX
            val dPL_dbsY = dPL_ddist * ddist_dbsY
            val dPL_dn = -10.0 * log10(dist)
            val dPL_dp0 = 1.0

            val dpred_dbsX = dPL_dbsX + dhGain_dbsX + dvGain_dbsX
            val dpred_dbsY = dPL_dbsY + dhGain_dbsY + dvGain_dbsY
            val dpred_dazimuth = dhGain_dazimuth
            val dpred_dbw = dhGain_dbw
            val dpred_dtilt = dvGain_dtilt
            val dpred_dh = dvGain_dh
            val dpred_dn = dPL_dn
            val dpred_dp0 = dPL_dp0

            grad[0] += de * dpred_dbsX
            grad[1] += de * dpred_dbsY
            grad[2] += de * dpred_dazimuth
            grad[3] += de * dpred_dbw
            grad[4] += de * dpred_dtilt
            grad[5] += de * dpred_dh
            grad[6] += de * dpred_dn
            grad[7] += de * dpred_dp0
        }

        return totalLoss to grad
    }

    private fun huberLoss(error: Double, delta: Double): Double {
        val absE = abs(error)
        return if (absE <= delta) {
            0.5 * error * error
        } else {
            delta * (absE - 0.5 * delta)
        }
    }

    private fun huberDeriv(error: Double, delta: Double): Double {
        return when {
            error > delta -> delta
            error < -delta -> -delta
            else -> error
        }
    }

    private fun normalizeAngle180(angle: Double): Double {
        var a = angle
        while (a > 180.0) a -= 360.0
        while (a <= -180.0) a += 360.0
        return a
    }

    private fun normalizeAngle360(angle: Double): Double {
        var a = angle
        while (a < 0.0) a += 360.0
        while (a >= 360.0) a -= 360.0
        return a
    }

    private fun dbToLinear(db: Double): Double = 10.0.pow(db / 10.0)

    private fun latToNorth(lat: Double, refLat: Double): Double =
        (lat - refLat) * PI / 180.0 * EARTH_RADIUS

    private fun lngToEast(lng: Double, refLng: Double, refLat: Double): Double =
        (lng - refLng) * PI / 180.0 * EARTH_RADIUS * cos(Math.toRadians(refLat))

    private fun northToLat(north: Double): Double =
        north / EARTH_RADIUS * 180.0 / PI

    private fun eastToLng(east: Double, lat: Double): Double =
        east / (EARTH_RADIUS * cos(Math.toRadians(lat))) * 180.0 / PI

    private fun Double.format(digits: Int) = String.format(java.util.Locale.US, "%.${digits}f", this)

    private data class LocalPoint(
        val east: Double,
        val north: Double,
        val rssi: Double
    )

    private data class OptResult(
        val x: Double, val y: Double,
        val azimuth: Double, val beamwidth: Double, val tilt: Double,
        val bsHeight: Double,
        val n: Double, val p0: Double,
        val huberLoss: Double,
        val rmse: Double, val iterations: Int
    )
}
