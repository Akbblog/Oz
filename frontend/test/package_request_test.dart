// Buying a package by request while card payments are closed: the checkout
// offers "Send request" instead of the card form.
import 'package:business_scraper_app/core/error_handler.dart';
import 'package:business_scraper_app/screens/checkout_screen.dart';
import 'package:business_scraper_app/services/api_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _Api extends ApiService {
  _Api({this.cardsOpen = false});

  final bool cardsOpen;
  final List<Map<String, dynamic>> sent = [];
  Object? failWith;

  @override
  Future<Map<String, dynamic>> getCheckoutConfig() async => {
        'provider': 'safepay',
        'environment': 'sandbox',
        'currency': 'USD',
        'checkout_available': cardsOpen,
        'unavailable_reason': cardsOpen ? '' : 'Card payments are launching soon. Please check back shortly.',
      };

  @override
  Future<Map<String, dynamic>> calculatePrice({required int packageId, String? promoCode}) async => {
        'subtotal_cents': 10000,
        'discount_cents': 0,
        'tax_cents': 0,
        'total_cents': 10000,
        'credits_to_receive': 2500,
        'bonus_credits': 0,
      };

  @override
  Future<void> requestPackage({required int packageId, String? promoCode, String? contact, String? message}) async {
    sent.add({'package_id': packageId, 'promo': promoCode, 'contact': contact, 'message': message});
    final f = failWith;
    if (f != null) {
      failWith = null;
      throw f;
    }
  }
}

const _growth = {'id': 5, 'name': 'Growth', 'credits': 2500, 'display_price_cents': 10000};

Future<void> _open(WidgetTester tester, _Api api, {Size size = const Size(1400, 1000)}) async {
  SharedPreferences.setMockInitialValues({});
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(
    home: CheckoutScreen(item: _growth, api: api),
    routes: {'/credits': (_) => const Scaffold(body: Text('CREDITS PAGE'))},
  ));
  for (var i = 0; i < 10; i++) {
    await tester.pump(const Duration(milliseconds: 100));
  }
}

void main() {
  testWidgets('with card payments closed the checkout sends a package request', (tester) async {
    final api = _Api();
    await _open(tester, api);
    expect(find.text('Request this package'), findsOneWidget);
    expect(find.byKey(const ValueKey('safepay-pay-button')), findsNothing);
    expect(find.textContaining('launching soon'), findsNothing);

    await tester.enterText(find.byKey(const ValueKey('package-request-contact')), ' +92 300 1234567 ');
    await tester.enterText(find.byKey(const ValueKey('package-request-message')), 'Bank transfer please');
    await tester.ensureVisible(find.byKey(const ValueKey('package-request-button')));
    await tester.tap(find.text('Send request for Growth'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 200));

    expect(api.sent.single,
        {'package_id': 5, 'promo': null, 'contact': '+92 300 1234567', 'message': 'Bank transfer please'});
    expect(find.byKey(const ValueKey('package-request-sent')), findsOneWidget);
    expect(find.textContaining('We received your request for Growth (US\$100.00)'), findsOneWidget);
    expect(find.byKey(const ValueKey('package-request-button')), findsNothing);

    await tester.tap(find.text('Back to Credits'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 500));
    expect(find.text('CREDITS PAGE'), findsOneWidget);
  });

  testWidgets('a refused request says why and can be sent again', (tester) async {
    final api = _Api()
      ..failWith = ApiException('You already have a request waiting. Our team will contact you about it.',
          statusCode: 400);
    await _open(tester, api, size: const Size(390, 800));
    await tester.ensureVisible(find.byKey(const ValueKey('package-request-button')));
    await tester.tap(find.byKey(const ValueKey('package-request-button')));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 200));
    expect(find.textContaining('already have a request waiting'), findsOneWidget);
    expect(find.byKey(const ValueKey('package-request-sent')), findsNothing);
    expect(tester.takeException(), isNull);

    await tester.ensureVisible(find.byKey(const ValueKey('package-request-button')));
    await tester.tap(find.byKey(const ValueKey('package-request-button')));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 200));
    expect(api.sent, hasLength(2));
    expect(find.byKey(const ValueKey('package-request-sent')), findsOneWidget);
  });

  testWidgets('with card payments open the card form stays', (tester) async {
    await _open(tester, _Api(cardsOpen: true));
    expect(find.byKey(const ValueKey('safepay-pay-button')), findsOneWidget);
    expect(find.text('Request this package'), findsNothing);
  });
}
