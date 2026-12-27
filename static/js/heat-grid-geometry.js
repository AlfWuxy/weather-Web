// 热暴露科研页和巡访工作台共用的几何计算，不依赖页面状态或地图库。
window.heatGridGeometry = (function () {
    'use strict';

    // 原生网格用于分析。正交外框仅用于显示，各页面自行决定输出精度。
    function rectifiedBounds(spatial, properties) {
        const resolution = spatial.native_nominal_resolution_m;
        const radius = spatial.native_sphere_radius_m;
        const lon = properties.center_lon_wgs84;
        const lat = properties.center_lat_wgs84;
        if (!Number.isFinite(resolution) || resolution <= 0 || !Number.isFinite(radius) || radius <= 0
            || !Number.isFinite(lon) || Math.abs(lon) > 180 || !Number.isFinite(lat) || Math.abs(lat) > 90) {
            return null;
        }
        const halfLat = resolution / (2 * radius) * 180 / Math.PI;
        const halfLon = halfLat / Math.cos(lat * Math.PI / 180);
        const west = lon - halfLon, east = lon + halfLon;
        const south = lat - halfLat, north = lat + halfLat;
        if (halfLon > 180 || !(west < east && south < north) || south < -90 || north > 90) return null;
        return {west, east, south, north};
    }

    // WGS84 → GCJ-02（与服务端 heat_risk_grid.wgs84_to_gcj02 同一公式）。
    const GCJ_A = 6378245.0;
    const GCJ_EE = 0.00669342162296594323;

    function gcjDelta(lon, lat) {
        const x = lon - 105.0;
        const y = lat - 35.0;
        const PI = Math.PI;
        let dLat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
        dLat += (20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0 / 3.0;
        dLat += (20.0 * Math.sin(y * PI) + 40.0 * Math.sin(y / 3.0 * PI)) * 2.0 / 3.0;
        dLat += (160.0 * Math.sin(y / 12.0 * PI) + 320.0 * Math.sin(y * PI / 30.0)) * 2.0 / 3.0;
        let dLon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
        dLon += (20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0 / 3.0;
        dLon += (20.0 * Math.sin(x * PI) + 40.0 * Math.sin(x / 3.0 * PI)) * 2.0 / 3.0;
        dLon += (150.0 * Math.sin(x / 12.0 * PI) + 300.0 * Math.sin(x / 30.0 * PI)) * 2.0 / 3.0;
        const radLat = lat / 180.0 * PI;
        const magic = 1 - GCJ_EE * Math.sin(radLat) * Math.sin(radLat);
        const sqrtMagic = Math.sqrt(magic);
        dLat = (dLat * 180.0) / ((GCJ_A * (1 - GCJ_EE)) / (magic * sqrtMagic) * PI);
        dLon = (dLon * 180.0) / (GCJ_A / sqrtMagic * Math.cos(radLat) * PI);
        return [dLon, dLat];
    }

    function wgsToGcj(lon, lat) {
        const d = gcjDelta(lon, lat);
        return [lon + d[0], lat + d[1]];
    }

    function gcjToWgs(lon, lat) {
        let wLon = lon;
        let wLat = lat;
        for (let i = 0; i < 12; i += 1) {
            const g = wgsToGcj(wLon, wLat);
            wLon -= g[0] - lon;
            wLat -= g[1] - lat;
        }
        return [wLon, wLat];
    }

    function haversineKm(lonA, latA, lonB, latB) {
        const toRad = Math.PI / 180;
        const dLat = (latB - latA) * toRad;
        const dLon = (lonB - lonA) * toRad;
        const h = Math.sin(dLat / 2) ** 2 + Math.cos(latA * toRad) * Math.cos(latB * toRad) * Math.sin(dLon / 2) ** 2;
        return 2 * 6371.0088 * Math.asin(Math.min(1, Math.sqrt(h)));
    }

    return Object.freeze({rectifiedBounds, wgsToGcj, gcjToWgs, haversineKm});
})();
