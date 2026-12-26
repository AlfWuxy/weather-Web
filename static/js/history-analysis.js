(() => {
    function correlation(xs, ys) {
        if (!xs.length || xs.length !== ys.length) return null;
        const avgX = xs.reduce((sum, value) => sum + value, 0) / xs.length;
        const avgY = ys.reduce((sum, value) => sum + value, 0) / ys.length;
        let numerator = 0;
        let dx = 0;
        let dy = 0;
        for (let i = 0; i < xs.length; i += 1) {
            const x = xs[i] - avgX;
            const y = ys[i] - avgY;
            numerator += x * y;
            dx += x * x;
            dy += y * y;
        }
        if (dx <= 0 || dy <= 0) return null;
        return numerator / Math.sqrt(dx * dy);
    }

    function lagCorrelations(series, visits) {
        const correlations = [];
        for (let lag = 0; lag <= 21; lag += 1) {
            const xs = [];
            const ys = [];
            // 先按日历下标平移，再剔除缺测配对，避免把间隔多日的观测挤到一起。
            for (let i = lag; i < visits.length; i += 1) {
                const x = series[i - lag];
                const y = visits[i];
                if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
                xs.push(x);
                ys.push(y);
            }
            correlations.push(correlation(xs, ys));
        }
        return correlations;
    }

    function bestLagFrom(correlations) {
        let bestLag = null;
        let bestAbs = -1;
        correlations.forEach((value, lag) => {
            if (Number.isFinite(value) && Math.abs(value) > bestAbs) {
                bestAbs = Math.abs(value);
                bestLag = lag;
            }
        });
        return bestLag;
    }

    function seriesStats(values) {
        const valid = values.filter(Number.isFinite);
        if (!valid.length) return null;
        const mean = valid.reduce((sum, value) => sum + value, 0) / valid.length;
        const variance = valid.reduce((sum, value) => sum + (value - mean) ** 2, 0) / valid.length;
        return { mean, std: Math.sqrt(variance) };
    }

    function anomalyDays(series, stats) {
        if (!stats || stats.std === 0) return 0;
        return series.filter(value =>
            Number.isFinite(value) && Math.abs((value - stats.mean) / stats.std) >= 1
        ).length;
    }

    function impactBand(value, stats) {
        if (!stats || stats.std <= 0) return 'low';
        const z = (value - stats.mean) / stats.std;
        if (z >= 1) return 'high';
        if (z >= 0.3) return 'medium';
        return 'low';
    }

    function likelihoodBand(value, stats) {
        if (!stats || stats.std <= 0) return 'low';
        const z = Math.abs((value - stats.mean) / stats.std);
        if (z >= 1.2) return 'high';
        if (z >= 0.6) return 'medium';
        return 'low';
    }

    function analyzeFactor(series, visits, dayCount) {
        const weatherStats = seriesStats(series);
        const visitStats = seriesStats(visits);
        const matrix = {
            high: { high: 0, medium: 0, low: 0 },
            medium: { high: 0, medium: 0, low: 0 },
            low: { high: 0, medium: 0, low: 0 }
        };
        const points = [];
        for (let i = 0; i < dayCount; i += 1) {
            const x = series[i];
            const y = visits[i];
            if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
            points.push({ x, y });
            matrix[impactBand(y, visitStats)][likelihoodBand(x, weatherStats)] += 1;
        }
        const correlations = lagCorrelations(series, visits);
        return {
            points,
            matrix,
            anomalyDays: anomalyDays(series, weatherStats),
            correlations,
            bestLag: bestLagFrom(correlations)
        };
    }

    window.HistoryAnalysis = { analyzeFactor };
})();
