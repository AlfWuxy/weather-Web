// 地图覆盖物的创建、定位和移除共用社区名，排名中的无坐标行不会占用地图位置。
window.createCommunityRiskMap = function createCommunityRiskMap(getPoints) {
    const initialView = { zoom: 12, center: [116.2, 29.27] };
    const overlays = new Map();
    let map = null;
    let initialized = false;

    function haversineDistanceMeters([lon1, lat1], [lon2, lat2]) {
        const toRad = (deg) => deg * Math.PI / 180;
        const dLat = toRad(lat2 - lat1);
        const dLon = toRad(lon2 - lon1);
        const a = Math.sin(dLat / 2) * Math.sin(dLat / 2)
            + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2))
            * Math.sin(dLon / 2) * Math.sin(dLon / 2);
        const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
        return 6371000 * c;
    }

    function computeCircleRadii(candidates) {
        // 目标：每个村庄尽量覆盖更大范围，同时严格避免重叠
        // 1) 先按风险/人口给目标半径
        // 2) 再受“最近邻间距的一半”约束
        // 3) 最后做迭代缩放，消除数值误差导致的重叠
        const count = candidates.length;
        const radii = new Array(count).fill(0);
        if (!count) {
            return radii;
        }

        const safetyGap = 26; // 米，圈与圈留出最小安全间隙
        const absoluteMax = 2200; // 米，防止圈过大影响可读性
        const absoluteMin = 35; // 米，保证可见

        for (let i = 0; i < count; i += 1) {
            const {risk, population} = candidates[i];

            // 风险和人口越大，目标覆盖半径越大（但后续会被无重叠约束裁剪）
            const target = 360 + Math.min(980, risk * 7.0) + Math.min(520, Math.sqrt(population) * 3.4);

            let nearest = null;
            for (let j = 0; j < count; j += 1) {
                if (i === j) continue;
                const d = haversineDistanceMeters(candidates[i].coords, candidates[j].coords);
                if (nearest === null || d < nearest) {
                    nearest = d;
                }
            }
            const noOverlapCap = nearest === null ? absoluteMax : Math.max(0, nearest / 2 - safetyGap);
            radii[i] = Math.max(absoluteMin, Math.min(target, noOverlapCap, absoluteMax));
        }

        // 迭代校正：成对检查，一旦发现重叠就等比例收缩双方
        for (let iter = 0; iter < 8; iter += 1) {
            let changed = false;
            for (let i = 0; i < count; i += 1) {
                for (let j = i + 1; j < count; j += 1) {
                    const d = haversineDistanceMeters(candidates[i].coords, candidates[j].coords);
                    if (d <= 0) continue;
                    const limit = Math.max(0, d - safetyGap);
                    const sum = radii[i] + radii[j];
                    if (sum > limit) {
                        const scale = limit / sum;
                        radii[i] = Math.max(absoluteMin, radii[i] * scale);
                        radii[j] = Math.max(absoluteMin, radii[j] * scale);
                        changed = true;
                    }
                }
            }
            if (!changed) break;
        }

        return radii;
    }

    function render() {
        if (!map) return;
        try {
            const hadPoints = overlays.size > 0;
            for (const {circle, marker, infoWindow, open} of overlays.values()) {
                circle.off('click', open);
                marker.off('click', open);
                infoWindow.close();
                map.remove(circle);
                map.remove(marker);
            }
            overlays.clear();

            const points = getPoints();
            const radii = computeCircleRadii(points);
            points.forEach((point, index) => {
                if (overlays.has(point.community)) return;
                const circle = new AMap.Circle({
                    center: point.coords, radius: Math.max(20, radii[index] || 120),
                    strokeColor: point.color, strokeWeight: 2, strokeOpacity: 0.9,
                    fillColor: point.color, fillOpacity: 0.24, zIndex: 60
                });
                const marker = new AMap.Marker({
                    position: point.coords, offset: new AMap.Pixel(-30, -20),
                    content: point.markerHtml, zIndex: 120
                });
                const infoWindow = new AMap.InfoWindow({
                    isCustom: false, offset: new AMap.Pixel(0, -25), content: point.popupHtml
                });
                const open = () => {
                    if (overlays.get(point.community)?.infoWindow === infoWindow) infoWindow.open(map, point.coords);
                };
                circle.on('click', open);
                marker.on('click', open);
                map.add([circle, marker]);
                overlays.set(point.community, {coords: point.coords, circle, marker, infoWindow, open});
            });
            if (overlays.size) map.setFitView();
            else if (hadPoints) map.setZoomAndCenter(initialView.zoom, initialView.center);
        } catch (error) {
            discardMap(map, error);
        }
    }

    function focus(community) {
        const overlay = overlays.get(community);
        if (!overlay) return;
        map.setZoomAndCenter(14, overlay.coords);
        overlay.open();
    }

    function showMapStatus(message) {
        const container = document.getElementById('map');
        container.innerHTML = '<div class="h-100 d-flex align-items-center justify-content-center text-center text-muted p-4">'
            + '<div><i class="bi bi-map fs-2 d-block mb-2"></i>' + message + '，风险表格与指标仍可正常查看。</div></div>';
    }

    function discardMap(instance, error) {
        map = null;
        overlays.clear();
        try {
            instance?.destroy?.();
        } catch (cleanupError) {
            console.warn('社区地图释放失败:', cleanupError);
        }
        showMapStatus('地图暂不可用');
        console.warn('社区地图暂不可用:', error);
    }

    function initialize() {
        if (initialized) return;
        let instance;
        let ready = false;
        try {
            document.getElementById('map').textContent = '';
            instance = new AMap.Map('map', {
                ...initialView, mapStyle: 'amap://styles/normal', viewMode: '2D'
            });
            instance.on('complete', () => {
                if (ready) return;
                ready = true;
                map = instance;
                render();
            });
            initialized = true;
        } catch (error) {
            discardMap(instance, error);
            return;
        }

        // 比例尺和工具栏是可选控件，失败不应打断地图或表格。
        try {
            AMap.plugin(['AMap.Scale', 'AMap.ToolBar'], () => {
                try {
                    instance.addControl(new AMap.Scale());
                    instance.addControl(new AMap.ToolBar());
                } catch (error) {
                    console.warn('社区地图控件初始化失败:', error);
                }
            });
        } catch (error) {
            console.warn('社区地图控件加载失败:', error);
        }
    }

    const script = document.getElementById('community-map-sdk');
    script?.addEventListener('load', initialize, {once: true});
    if (typeof window.AMap?.Map === 'function') {
        initialize();
    } else {
        showMapStatus(script || window.AMap ? '地图暂不可用' : '地图密钥未配置');
    }
    return {render, focus};
};
