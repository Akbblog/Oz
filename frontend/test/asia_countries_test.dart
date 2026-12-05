import 'package:business_scraper_app/core/search_source.dart';
import 'package:business_scraper_app/screens/landing/hero_globe.dart';
import 'package:business_scraper_app/widgets/country_flag_badge.dart';
import 'package:flutter_test/flutter_test.dart';

/// The countries added in the Asia pass, as the API names them.
const _asia = [
  'Afghanistan', 'Armenia', 'Azerbaijan', 'Bahrain', 'Bangladesh', 'Bhutan', 'Brunei', 'Cambodia', 'Cyprus',
  'Georgia', 'Hong Kong', 'Iran', 'Iraq', 'Israel', 'Japan', 'Jordan', 'Kazakhstan', 'Kuwait', 'Kyrgyzstan',
  'Laos', 'Lebanon', 'Macau', 'Maldives', 'Mongolia', 'Myanmar', 'Nepal', 'Oman', 'Pakistan', 'Palestine',
  'Philippines', 'South Korea', 'Sri Lanka', 'Syria', 'Taiwan', 'Tajikistan', 'Thailand', 'Timor-Leste',
  'Turkey', 'Turkmenistan', 'Uzbekistan', 'Vietnam', 'Yemen',
];

void main() {
  test('every added country has a real flag and a place on the globe', () {
    expect(_asia, hasLength(42));
    final codes = <String>{};
    for (final c in _asia) {
      expect(CountryFlagBadge.hasFlag(c), isTrue, reason: '$c has no flag');
      expect(codes.add(CountryFlagBadge.isoCodeFor(c)!), isTrue, reason: '$c shares a flag code');
      final at = kCountryCenters[c];
      expect(at, isNotNull, reason: '$c has no globe pin');
      expect(at!.$1, inInclusiveRange(-12, 52));
      expect(at.$2, inInclusiveRange(30, 146));
    }
    expect(CountryFlagBadge.isoCodeFor('Pakistan'), 'PK');
    expect(CountryFlagBadge.isoCodeFor('South Korea'), 'KR');
    expect(CountryFlagBadge.isoCodeFor('türkiye'), 'TR');
    expect(CountryFlagBadge.isoCodeFor('Macao'), 'MO');
  });

  test('the older countries keep their flags and pins', () {
    for (final c in ['USA', 'UK', 'UAE', 'KSA', 'India', 'China', 'Finland']) {
      expect(CountryFlagBadge.hasFlag(c), isTrue);
      expect(kCountryCenters.containsKey(c), isTrue);
    }
  });

  test('Active advertisers is not offered where Meta serves no ads', () {
    expect(SearchSource.advertisersUnsupportedCountries, {'China', 'Iran', 'Syria'});
  });
}
