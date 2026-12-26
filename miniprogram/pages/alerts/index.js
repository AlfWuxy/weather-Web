const { boundPage } = require('../../utils/binding');

Page(boundPage({
  data: {
    pairId: null, loading: false, loadError: false, warnings: null, location: {}, weather: {},
  },

  onLoad(options) {
    this.setData({ pairId: options.pair_id ? parseInt(options.pair_id, 10) : null });
  },

  refresh() {
    if (this.data.pairId) return this.loadAlerts(this.data.pairId);
    this.setData({ loadError: true });
  },

  loadAlerts(pairId) {
    const request = this.beginRequest({ warnings: null, location: {}, weather: {} });
    if (!request) return;
    return request.run({ method: 'GET', path: `/mp/api/v1/alerts?pair_id=${pairId}` }, (data) => {
      if (!data || !Array.isArray(data.warnings)) throw new Error('invalid_alerts');
      this.setData({ warnings: data.warnings, location: data.location || {}, weather: data.weather || {} });
    });
  },
}));
