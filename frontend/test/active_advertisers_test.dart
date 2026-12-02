import 'dart:convert';

import 'package:business_scraper_app/core/download_helper.dart';
import 'package:business_scraper_app/providers/active_searches_provider.dart';
import 'package:business_scraper_app/providers/auth_provider.dart';
import 'package:business_scraper_app/providers/credit_provider.dart';
import 'package:business_scraper_app/providers/scraper_provider.dart';
import 'package:business_scraper_app/providers/search_setup_provider.dart';
import 'package:business_scraper_app/screens/find/details_step.dart';
import 'package:business_scraper_app/screens/find/find_common.dart';
import 'package:business_scraper_app/screens/find/location_step.dart';
import 'package:business_scraper_app/screens/results_screen.dart';
import 'package:business_scraper_app/services/api_service.dart';
import 'package:business_scraper_app/widgets/app_shell_common.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _Auth extends AuthProvider {
  _Auth({required this.admin});
  final bool admin;

  @override
  bool get isAuthenticated => true;
  @override
  bool get isRestoring => false;
  @override
  bool get isLoading => false;
  @override
  bool get isAdmin => admin;
}

class _Api extends ApiService {
  /// Bodies of POST /api/jobs, as sent.
  final List<Map<String, dynamic>> jobBodies = [];
  final List<List<int>> estimateCalls = [];

  @override
  Future<bool> healthCheck() async => true;

  @override
  Future<List<String>> getCountries() async => ['USA', 'Canada', 'China'];

  @override
  Future<Map<String, List<String>>> getStates() async => {
        'USA': ['California', 'Texas'],
        'Canada': ['Ontario', 'Quebec'],
        'China': ['Guangdong'],
      };

  @override
  Future<Map<String, dynamic>> getLocationsSummary() async => {
        'USA': {
          'region_term': 'state',
          'regions': {'California': 3, 'Texas': 1},
        },
        'Canada': {
          'region_term': 'province',
          'regions': {'Ontario': 2, 'Quebec': 5},
        },
        'China': {
          'region_term': 'province',
          'regions': {'Guangdong': 4},
        },
      };

  @override
  Future<List<String>> getCities(String state) async => ['Austin, $state'];

  @override
  Future<Map<String, dynamic>> getJobs(
          {int? limit, int? offset, String? status, String? q, DateTime? from, DateTime? to, String? sort}) async =>
      {'jobs': <Map<String, dynamic>>[], 'total': 0, 'counts': <String, int>{}, 'paginated': true};

  @override
  Future<Map<String, dynamic>> estimateJobCost({
    required int numCities,
    int maxResultsPerCity = 10,
    List<String> requiredFields = const [],
    bool exactLeadDetails = false,
  }) async {
    estimateCalls.add([numCities, maxResultsPerCity]);
    return {'estimated_cost': 10 + numCities * 35, 'per_result': 3, 'exact_lead_details': exactLeadDetails};
  }

  @override
  Future<List<Map<String, dynamic>>> getActiveJobs() async => [];

  Map<String, dynamic> _job(Map<String, dynamic> body) => {
        'job_id': 'j1',
        'status': 'running',
        'category': body['category'],
        'cities': body['cities_data'],
        'total_cities': (body['cities_data'] as List).length,
        'max_results_per_city': body['max_results_per_city'],
        'source': body['source'] ?? 'maps',
        'logs': <String>[],
      };

  @override
  Future<Map<String, dynamic>> postJob(Map<String, dynamic> body, {String? idempotencyKey}) async {
    // Through JSON, like the real request.
    jobBodies.add(Map<String, dynamic>.from(jsonDecode(jsonEncode(body)) as Map));
    return _job(body);
  }

  @override
  Future<Map<String, dynamic>> getJobStatus(String jobId,
          {bool includeResults = true, int? logsAfter, Duration? requestTimeout}) async =>
      _job(jobBodies.last);
}

class _Harness {
  _Harness({required this.admin}) : api = _Api() {
    setup = SearchSetupProvider(autoLoad: false);
    scraper = ScraperProvider(api: api);
  }

  final bool admin;
  final _Api api;
  late final SearchSetupProvider setup;
  late final ScraperProvider scraper;
  final List<String> pushed = [];

  Widget app(String initialRoute) {
    return MultiProvider(
      providers: [
        ChangeNotifierProvider<AuthProvider>(create: (_) => _Auth(admin: admin)),
        ChangeNotifierProvider<ScraperProvider>.value(value: scraper),
        ChangeNotifierProvider<CreditProvider>.value(value: CreditProvider.instance),
        ChangeNotifierProvider<SearchSetupProvider>.value(value: setup),
        ChangeNotifierProvider(create: (_) => ActiveSearchesProvider(api: api)),
      ],
      child: MaterialApp(
        initialRoute: initialRoute,
        onGenerateRoute: (settings) {
          pushed.add(settings.name ?? '');
          final path = Uri.parse(settings.name ?? '/').path;
          Widget page;
          if (path == '/find') {
            page = FindLocationStep(api: api);
          } else if (path == '/find/details') {
            page = FindDetailsStep(api: api);
          } else {
            page = Text('page ${settings.name}');
          }
          return MaterialPageRoute<void>(settings: settings, builder: (_) => Scaffold(body: page));
        },
      ),
    );
  }

  /// Stops the job poller and lets its last timer run out.
  Future<void> stop(WidgetTester tester) async {
    scraper.dispose();
    await tester.pump(const Duration(seconds: 3));
  }
}

void _size(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(tester.view.resetDevicePixelRatio);
}

Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 8; i++) {
    await tester.pump(const Duration(milliseconds: 100));
  }
}

Finder _fieldWithHint(String hint) =>
    find.byWidgetPredicate((w) => w is TextField && w.decoration?.hintText == hint);

Map<String, dynamic> _lead({String? adUrl}) => {
      'lead_id': 7,
      'business_name': 'Bright Smile Dental',
      'category': 'Dentists',
      'city': 'All areas',
      'state': 'Texas',
      'phone': '+1 512 555 0100',
      'address': '1 Congress Ave, Austin',
      'google_maps_url': 'https://maps.google.com/?cid=7',
      'ad_url': adUrl,
    };

const _adUrl = 'https://www.facebook.com/ads/library/?id=123456';

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
    CreditProvider.instance.clear();
  });

  group('mode switch', () {
    testWidgets('a non-admin sees no switch and no trace of the mode', (tester) async {
      _size(tester, const Size(1440, 900));
      final h = _Harness(admin: false);
      // Even a stale in-memory flag does nothing for a non-admin.
      h.setup.setAdvertiserMode(true);
      await tester.pumpWidget(h.app('/find'));
      await _settle(tester);

      expect(find.byType(FindModeSwitch), findsNothing);
      expect(find.text('Active advertisers'), findsNothing);
      expect(find.text('Admin'), findsNothing);
      expect(find.text('China'), findsOneWidget);
      expect(find.textContaining('cities to choose from'), findsOneWidget);

      await tester.tap(find.text('United States'));
      await _settle(tester);
      expect(find.text('Choose a state to see its cities.'), findsOneWidget, reason: 'the normal city flow');
      await h.stop(tester);
    });

    testWidgets('an admin sees the switch; the normal mode stays the default', (tester) async {
      _size(tester, const Size(1440, 900));
      final h = _Harness(admin: true);
      await tester.pumpWidget(h.app('/find'));
      await _settle(tester);

      expect(find.byType(FindModeSwitch), findsOneWidget);
      expect(find.text('Google Maps'), findsOneWidget);
      expect(find.text('Active advertisers'), findsOneWidget);
      expect(find.text('Admin'), findsOneWidget);
      expect(h.setup.isAdvertiserMode, isFalse);
      expect(find.text('China'), findsOneWidget);

      await tester.tap(find.text('Active advertisers'));
      await _settle(tester);
      expect(h.setup.isAdvertiserMode, isTrue);
      expect(find.text('China'), findsNothing, reason: 'not supported in this mode');
      expect(find.text('All countries (2)'), findsOneWidget);
      expect(find.textContaining('Meta Ad Library'), findsOneWidget);
      await h.stop(tester);
    });
  });

  testWidgets('admin: country, state, details (no city step) and a meta_ads job request', (tester) async {
    _size(tester, const Size(1440, 900));
    final h = _Harness(admin: true);
    // A normal selection made earlier must survive the advertiser search.
    h.setup
      ..setCountry('Canada')
      ..setRegion('Quebec')
      ..addCities(['Montreal, Quebec']);
    await tester.pumpWidget(h.app('/find'));
    await _settle(tester);

    await tester.tap(find.text('Active advertisers'));
    await _settle(tester);
    expect(find.text('No regions selected yet'), findsOneWidget);

    await tester.tap(find.text('United States'));
    await _settle(tester);
    expect(find.text('Change country?'), findsNothing);
    expect(find.text('No states selected yet'), findsOneWidget);
    expect(find.text('Select at least one state'), findsOneWidget);
    expect(_fieldWithHint('Search cities in Texas'), findsNothing);

    await tester.tap(find.text('Texas'));
    await _settle(tester);
    expect(h.setup.adRegions, ['Texas']);
    expect(find.text('1 state selected'), findsOneWidget);
    expect(find.text('Up to 45 credits at 10 leads per state'), findsOneWidget);
    expect(h.api.estimateCalls.last, [1, 10], reason: 'num_cities is the number of regions');

    await tester.tap(find.text('Continue with 1 state'));
    await _settle(tester);
    expect(h.pushed.last, '/find/details');
    expect(h.pushed.where((r) => r.contains('region=')), isEmpty, reason: 'no city level');

    expect(find.text('Leads per state (maximum)'), findsOneWidget);
    expect(find.text('States (1)'), findsOneWidget);
    expect(find.text('Edit states'), findsOneWidget);
    expect(find.textContaining('Cities'), findsNothing);
    expect(find.text('Add a city not listed'), findsNothing);
    expect(find.text('Montreal'), findsNothing);

    await tester.enterText(_fieldWithHint('for example dentists'), 'Dentists');
    await _settle(tester);
    await tester.tap(find.text('Start search · 45 credits'));
    await _settle(tester);

    expect(h.api.jobBodies, [
      {
        'category': 'Dentists',
        'cities_data': ['All areas, Texas'],
        'max_results_per_city': 10,
        'required_fields': ['email', 'phone', 'website', 'address'],
        'exact_lead_details': true,
        'source': 'meta_ads',
      },
    ]);
    expect(h.scraper.currentJob!.isAdvertiserSearch, isTrue);
    expect(find.text('page /searches/j1'), findsOneWidget);

    // The city selection and its drafts are untouched.
    expect(h.setup.country, 'Canada');
    expect(h.setup.cities, ['Montreal, Quebec']);
    await h.setup.persist();
    final prefs = await SharedPreferences.getInstance();
    final draft = jsonDecode(prefs.getString(SearchSetupProvider.locationDraftKey)!) as Map;
    expect(draft['country'], 'Canada');
    expect(draft['cities'], ['Montreal, Quebec']);
    expect(prefs.getString(SearchSetupProvider.searchDraftKey), isNot(contains('Texas')));
    await h.stop(tester);
  });

  testWidgets('phone 360 px: switch, state list and details lay out without overflow', (tester) async {
    _size(tester, const Size(360, 800));
    final h = _Harness(admin: true);
    await tester.pumpWidget(h.app('/find'));
    await _settle(tester);
    await tester.tap(find.text('Active advertisers'));
    await _settle(tester);
    expect(tester.takeException(), isNull);

    await tester.tap(find.text('Canada'));
    await _settle(tester);
    await tester.tap(find.text('Quebec'));
    await tester.tap(find.text('Ontario'));
    await _settle(tester);
    expect(find.text('2 provinces selected'), findsOneWidget);
    expect(h.pushed.where((r) => r.contains('region=')), isEmpty, reason: 'no city level on phones either');
    expect(tester.takeException(), isNull);

    await tester.tap(find.text('Continue with 2 provinces'));
    await _settle(tester);
    expect(find.text('Leads per province (maximum)'), findsOneWidget);
    expect(find.text('Provinces (2)'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await h.stop(tester);
  });

  testWidgets('a normal search sends no source, even for an admin', (tester) async {
    _size(tester, const Size(1440, 900));
    final h = _Harness(admin: true);
    h.setup
      ..setCountry('USA')
      ..setRegion('Texas')
      ..addCities(['Austin, Texas'])
      ..setCategory('Dentists');
    await tester.pumpWidget(h.app('/find/details'));
    await _settle(tester);

    expect(find.text('Leads per city (maximum)'), findsOneWidget);
    await tester.tap(find.text('Start search · 45 credits'));
    await _settle(tester);
    expect(h.api.jobBodies.single.containsKey('source'), isFalse);
    expect(h.api.jobBodies.single['cities_data'], ['Austin, Texas']);
    await h.stop(tester);
  });

  test('"Run again" of an advertiser search restores the mode and its regions', () {
    final setup = SearchSetupProvider(autoLoad: false);
    setup.addCities(['Montreal, Quebec']);
    setup.loadFromJob({
      'source': 'meta_ads',
      'category': 'Dentists',
      'country': 'USA',
      'cities': ['All areas, California', 'All areas, Texas'],
      'max_results_per_city': 20,
    });
    expect(setup.isAdvertiserMode, isTrue);
    expect(setup.adCountry, 'USA');
    expect(setup.adRegions, ['California', 'Texas']);
    expect(setup.cities, ['Montreal, Quebec'], reason: 'never turned into "All areas" cities');
    expect(setup.maxResultsPerCity, 20);

    setup.loadFromJob({
      'category': 'Plumbers',
      'cities': ['Austin, Texas'],
    });
    expect(setup.isAdvertiserMode, isFalse);
    expect(setup.cities, ['Austin, Texas']);
    setup.dispose();
  });

  group('results', () {
    Future<void> pumpCard(WidgetTester tester, Map<String, dynamic> lead, LeadActions actions) async {
      _size(tester, const Size(820, 800));
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: LeadCard(lead: lead, selected: false, onSelected: (_) {}, actions: actions),
          ),
        ),
      ));
      await tester.pumpAndSettle();
    }

    LeadActions actions(List<String> calls) => LeadActions(
          call: (p) => calls.add('call'),
          email: (e) => calls.add('email'),
          website: (w) => calls.add('website'),
          maps: (l) => calls.add('maps'),
          copy: (t, what) => calls.add('copy:$what:$t'),
          ad: (u) => calls.add('ad:$u'),
        );

    testWidgets('a lead with ad_url shows "View ad", which opens that link', (tester) async {
      final calls = <String>[];
      await pumpCard(tester, _lead(adUrl: _adUrl), actions(calls));

      expect(find.text('View ad'), findsOneWidget);
      expect(find.text('Dentists · Texas'), findsOneWidget, reason: '"All areas, Texas" reads as the region');
      await tester.tap(find.text('View ad'));
      expect(calls, ['ad:$_adUrl']);

      await tester.tap(find.text('Copy'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Copy ad link'));
      await tester.pumpAndSettle();
      expect(calls.last, 'copy:ad link:$_adUrl');
    });

    testWidgets('a lead without ad_url has no "View ad"', (tester) async {
      final calls = <String>[];
      for (final lead in [_lead(), _lead(adUrl: ''), _lead(adUrl: 'not a link')]) {
        await pumpCard(tester, lead, actions(calls));
        expect(find.text('View ad'), findsNothing);
        expect(find.text('Map'), findsOneWidget);
        await tester.tap(find.text('Copy'));
        await tester.pumpAndSettle();
        expect(find.text('Copy ad link'), findsNothing);
        await tester.tapAt(const Offset(5, 700));
        await tester.pumpAndSettle();
      }
    });

    testWidgets('the results screen shows "View ad" only on leads that have a link', (tester) async {
      _size(tester, const Size(1600, 900));
      await tester.pumpWidget(MaterialApp(
        home: ResultsScreen(
          jobId: 'job-1',
          title: 'Leads',
          overrideResults: [
            _lead(adUrl: _adUrl),
            {..._lead(), 'lead_id': 8, 'business_name': 'No Ads Dental'},
          ],
        ),
      ));
      await tester.pumpAndSettle();
      expect(find.text('View ad'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    test('client exports add the ad link column only when a lead has one', () {
      final plain = [_lead()];
      final withAd = [_lead(), _lead(adUrl: _adUrl)];
      expect(leadExportColumns(plain), leadCsvColumns);
      expect(leadsToCsv(plain, columns: leadExportColumns(plain)).split('\r\n').first, isNot(contains('ad_url')));

      final csv = leadsToCsv(withAd, columns: leadExportColumns(withAd)).split('\r\n');
      expect(csv.first, endsWith('google_maps_url,ad_url'));
      expect(csv[1], endsWith('https://maps.google.com/?cid=7,'));
      expect(csv[2], endsWith(',$_adUrl'));
      expect(leadsToClipboardText(withAd), contains('Ad: $_adUrl'));
      expect(leadsToClipboardText(plain), isNot(contains('Ad:')));
    });
  });

  group('search lists', () {
    final job = <String, dynamic>{
      'job_id': 'j1',
      'source': 'meta_ads',
      'status': 'completed',
      'category': 'Dentists',
      'country': 'USA',
      'cities': ['All areas, California', 'All areas, Texas'],
      'total_cities': 2,
      'result_count': 12,
    };

    test('an advertiser search names its regions, not "All areas" cities', () {
      expect(jobIsAdvertiserSearch(job), isTrue);
      expect(jobCitiesSummary(job), 'California, Texas · USA');
      expect(jobCitiesInPlace(job), '2 regions in USA');
      expect(jobIsAdvertiserSearch({...job, 'source': null}), isFalse, reason: 'old jobs are Google Maps searches');
      expect(jobIsAdvertiserSearch({...job}..remove('source')), isFalse);
    });

    testWidgets('it carries the "Active advertisers" label; a normal search does not', (tester) async {
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: Column(children: [
            JobCitiesLine(job: job),
            JobCitiesLine(job: {
              ...job,
              'source': 'maps',
              'cities': ['Austin, Texas']
            }),
          ]),
        ),
      ));
      expect(find.byType(AdvertiserModeTag), findsOneWidget);
      expect(find.text('Active advertisers'), findsOneWidget);
      expect(find.text('California, Texas · USA'), findsOneWidget);
      expect(find.text('Austin · Texas, USA'), findsOneWidget);
    });
  });
}
