/// Where a search gets its businesses from (`source` of POST /api/jobs and of
/// every job payload).
///
/// * [maps] — Google Maps, the default; old jobs carry no `source`.
/// * [metaAds] — "Active advertisers" (admins only): businesses running ads
///   now, from the Meta Ad Library. Its unit is a state/region, sent as one
///   `"All areas, <Region>"` entry per region instead of a city.
class SearchSource {
  SearchSource._();

  static const String maps = 'maps';
  static const String metaAds = 'meta_ads';

  /// Name of the [metaAds] mode in the UI.
  static const String advertisersLabel = 'Active advertisers';

  /// Countries the backend rejects (422) in [metaAds] mode.
  static const Set<String> advertisersUnsupportedCountries = {'China', 'Iran', 'Syria'};

  static const String _allAreas = 'All areas';

  static bool isAdvertisers(Object? source) => '${source ?? ''}'.trim() == metaAds;

  /// "California" -> "All areas, California".
  static String allAreasEntry(String region) => '$_allAreas, ${region.trim()}';

  /// "All areas, California" -> "California"; null for a normal city.
  static String? regionOfAllAreas(String entry) {
    final i = entry.lastIndexOf(',');
    if (i < 0) return null;
    if (entry.substring(0, i).trim().toLowerCase() != _allAreas.toLowerCase()) return null;
    final region = entry.substring(i + 1).trim();
    return region.isEmpty ? null : region;
  }

  /// A requested place for display: "All areas, California" -> "California";
  /// anything else is returned as it is.
  static String displayPlace(String entry) => regionOfAllAreas(entry) ?? entry;
}

/// True for a job map of an "Active advertisers" search.
bool jobIsAdvertiserSearch(Map<String, dynamic> job) => SearchSource.isAdvertisers(job['source']);

/// The lead's link to a currently active ad in the Meta Ad Library (`ad_url`),
/// when it is a real http(s) link; null otherwise (every normal lead).
Uri? leadAdUri(Map<String, dynamic> lead) {
  final raw = '${lead['ad_url'] ?? ''}'.trim();
  if (raw.isEmpty) return null;
  final u = Uri.tryParse(raw);
  if (u == null || (u.scheme != 'https' && u.scheme != 'http') || u.host.isEmpty) return null;
  return u;
}
