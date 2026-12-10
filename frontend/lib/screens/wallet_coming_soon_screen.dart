import 'package:flutter/material.dart';
import '../core/theme/app_breakpoints.dart';
import '../core/theme/app_colors.dart';
import '../core/theme/app_spacing.dart';
import '../core/theme/app_typography.dart';
import '../core/utils/responsive_utils.dart';
import '../services/api_service.dart';
import '../widgets/app_shell.dart';
import '../widgets/gradient_button.dart';

class WalletComingSoonScreen extends StatefulWidget {
  const WalletComingSoonScreen({super.key});

  @override
  State<WalletComingSoonScreen> createState() => _WalletComingSoonScreenState();
}

class _WalletComingSoonScreenState extends State<WalletComingSoonScreen> {
  final ApiService _apiService = ApiService();

  bool _loading = true;
  int _creditBalance = 0;

  // Credit history (GET /api/credits/history), shown in both payment modes.
  List<Map<String, dynamic>> _history = const [];
  bool _historyLoading = true;
  Object? _historyError;
  int _historyShown = 20;
  List<String> _methods = const [];
  bool _enableLivePayments = false;

  @override
  void initState() {
    super.initState();
    _load();
  }

  void _showMoreHistory() => setState(() => _historyShown += 20);

  Future<void> _loadHistory() async {
    setState(() {
      _historyLoading = true;
      _historyError = null;
    });
    try {
      final items = await _apiService.getCreditHistory();
      if (!mounted) return;
      setState(() {
        _history = items;
        _historyLoading = false;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _historyError = e;
        _historyLoading = false;
      });
    }
  }

  Future<void> _load() async {
    setState(() => _loading = true);
    _loadHistory();

    Map<String, dynamic> balance = {};
    Map<String, dynamic> flags = {};

    try {
      balance = await _apiService.getCreditBalance();
    } catch (_) {
      balance = {};
    }

    try {
      flags = await _apiService.getFeatureFlags();
    } catch (_) {
      flags = {};
    }

    final rawBalance = balance['balance'];
    final creditBalance = rawBalance is num
        ? rawBalance.toInt()
        : (rawBalance is String ? int.tryParse(rawBalance) ?? 0 : 0);

    final rawEnabled = flags['enable_live_payments'];
    final enabled = rawEnabled == true ||
        (rawEnabled is String && rawEnabled.toLowerCase().trim() == 'true');
    final rawMethods = flags['payment_methods_enabled'];
    final methods = rawMethods is List
        ? rawMethods.map((m) => m.toString().trim().toLowerCase()).toList()
        : <String>['safepay'];

    if (!mounted) return;
    setState(() {
      _creditBalance = creditBalance;
      _enableLivePayments = enabled;
      final filtered = methods.where((m) => m == 'safepay').toSet().toList();
      _methods = filtered.isEmpty ? const ['safepay'] : filtered;
      _loading = false;
    });
  }

  @override
  Widget build(BuildContext context) {
    final layoutType =
        AppBreakpoints.getLayoutType(MediaQuery.of(context).size.width);
    final padding = ResponsiveUtils.getScreenPadding(layoutType);

    // Inside the app shell (/credits) the shell provides title and
    // navigation: body only, no second header or back button.
    final embedded = context.findAncestorWidgetOfExactType<AppShell>() != null;

    return Scaffold(
      backgroundColor: AppColors.backgroundDark,
      body: SafeArea(
        top: !embedded,
        child: Stack(
          children: [
            // Background gradient
            Positioned.fill(
              child: Container(
                decoration: BoxDecoration(
                  gradient: RadialGradient(
                    colors: [
                      AppColors.primaryBlue.withValues(alpha: 0.15),
                      Colors.transparent,
                    ],
                    radius: 1.5,
                    center: const Alignment(0, -1.5),
                  ),
                ),
              ),
            ),
            Column(
              children: [
                if (!embedded) _buildHeader(),
                Expanded(
                  child: _loading
                      ? const Center(
                          child: CircularProgressIndicator(
                            color: AppColors.primaryBlue,
                          ),
                        )
                      : RefreshIndicator(
                          onRefresh: _load,
                          color: AppColors.primaryBlue,
                          child: SingleChildScrollView(
                            physics: const AlwaysScrollableScrollPhysics(),
                            padding: EdgeInsets.all(padding),
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.stretch,
                              children: [
                                _buildBalanceCard(),
                                const SizedBox(height: AppSpacing.md),
                                _buildComingSoonBanner(),
                                const SizedBox(height: AppSpacing.lg),
                                _buildRequestCreditsCard(),
                                const SizedBox(height: AppSpacing.lg),
                                _buildHistorySection(),
                                const SizedBox(height: AppSpacing.xl),
                              ],
                            ),
                          ),
                        ),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildHeader() {
    return Container(
      padding: const EdgeInsets.symmetric(
        horizontal: AppSpacing.md,
        vertical: AppSpacing.sm,
      ),
      decoration: BoxDecoration(
        color: AppColors.backgroundDark.withValues(alpha: 0.8),
        border: Border(
          bottom: BorderSide(color: Colors.white.withValues(alpha: 0.06)),
        ),
      ),
      child: Row(
        children: [
          IconButton(
            onPressed: () {
              if (Navigator.of(context).canPop()) Navigator.of(context).pop();
            },
            icon: const Icon(Icons.arrow_back_rounded, color: Colors.white),
          ),
          Expanded(
            child: Text(
              'Billing & Payments',
              textAlign: TextAlign.center,
              style: AppTypography.titleMedium.copyWith(
                color: Colors.white,
                fontWeight: FontWeight.w800,
              ),
            ),
          ),
          IconButton(
            tooltip: 'Refresh',
            onPressed: _load,
            icon: const Icon(Icons.refresh_rounded, color: Colors.white70),
          ),
        ],
      ),
    );
  }

  Widget _buildBalanceCard() {
    return Container(
      width: double.infinity,
      padding: const EdgeInsets.all(AppSpacing.xl),
      decoration: BoxDecoration(
        gradient: LinearGradient(
          colors: [
            AppColors.primaryBlue.withValues(alpha: 0.35),
            AppColors.primaryBlueDark.withValues(alpha: 0.2),
          ],
          begin: Alignment.topLeft,
          end: Alignment.bottomRight,
        ),
        borderRadius: AppSpacing.borderRadiusLg,
        border: Border.all(
          color: AppColors.primaryBlue.withValues(alpha: 0.4),
        ),
        boxShadow: [
          BoxShadow(
            color: AppColors.primaryBlue.withValues(alpha: 0.2),
            blurRadius: 24,
            spreadRadius: -8,
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Container(
                width: 36,
                height: 36,
                decoration: BoxDecoration(
                  color: Colors.white.withValues(alpha: 0.12),
                  borderRadius: BorderRadius.circular(10),
                ),
                child: const Icon(
                  Icons.account_balance_wallet_rounded,
                  color: Colors.white,
                  size: 18,
                ),
              ),
              const SizedBox(width: AppSpacing.sm),
              Text(
                'CURRENT BALANCE',
                style: AppTypography.labelSmall.copyWith(
                  color: Colors.white60,
                  letterSpacing: 1.2,
                  fontWeight: FontWeight.w700,
                ),
              ),
            ],
          ),
          const SizedBox(height: AppSpacing.md),
          Row(
            crossAxisAlignment: CrossAxisAlignment.baseline,
            textBaseline: TextBaseline.alphabetic,
            children: [
              Text(
                '$_creditBalance',
                style: AppTypography.displaySmall.copyWith(
                  color: Colors.white,
                  fontWeight: FontWeight.w800,
                  fontSize: 40,
                ),
              ),
              const SizedBox(width: AppSpacing.sm),
              Text(
                'credits',
                style: AppTypography.bodyLarge.copyWith(
                  color: Colors.white54,
                  fontWeight: FontWeight.w600,
                ),
              ),
            ],
          ),
          const SizedBox(height: AppSpacing.sm),
          // Balance indicator bar
          ClipRRect(
            borderRadius: BorderRadius.circular(4),
            child: LinearProgressIndicator(
              minHeight: 4,
              value: _creditBalance > 0
                  ? (_creditBalance / 500).clamp(0.0, 1.0)
                  : 0.0,
              backgroundColor: Colors.white.withValues(alpha: 0.1),
              valueColor: const AlwaysStoppedAnimation<Color>(Colors.white70),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildComingSoonBanner() {
    final title = _enableLivePayments
        ? 'Payments enabled'
        : 'Buy credits by request';
    final subtitle = _enableLivePayments
        ? 'Live payments are enabled. You can use the full wallet experience.'
        : 'Card payment is not open yet. Choose a package and send a request; our team will tell you how to pay.';

    final icon = _enableLivePayments
        ? Icons.check_circle_outline_rounded
        : Icons.schedule_rounded;
    final color =
        _enableLivePayments ? AppColors.successGreen : AppColors.warningYellow;

    return Container(
      padding: const EdgeInsets.symmetric(
        horizontal: AppSpacing.md,
        vertical: AppSpacing.sm,
      ),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.08),
        borderRadius: AppSpacing.borderRadiusMd,
        border: Border.all(color: color.withValues(alpha: 0.25)),
      ),
      child: Row(
        children: [
          Icon(icon, color: color, size: 18),
          const SizedBox(width: AppSpacing.sm),
          Expanded(
            child: Text(
              '$title - $subtitle',
              style: AppTypography.bodySmall.copyWith(
                color: Colors.white70,
                height: 1.4,
              ),
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildPaymentMethodsSection(LayoutType layoutType) {
    final methods = _methods.isEmpty ? const <String>['safepay'] : _methods;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          children: [
            Icon(
              Icons.credit_card_rounded,
              color: Colors.white54,
              size: 18,
            ),
            const SizedBox(width: AppSpacing.xs),
            Text(
              'Payment Methods',
              style: AppTypography.titleSmall.copyWith(
                color: Colors.white,
                fontWeight: FontWeight.w700,
              ),
            ),
            const Spacer(),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
              decoration: BoxDecoration(
                color: AppColors.warningYellow.withValues(alpha: 0.12),
                borderRadius: BorderRadius.circular(20),
                border: Border.all(
                  color: AppColors.warningYellow.withValues(alpha: 0.3),
                ),
              ),
              child: Text(
                'Coming soon',
                style: AppTypography.labelSmall.copyWith(
                  color: AppColors.warningYellow,
                  fontWeight: FontWeight.w700,
                  fontSize: 10,
                ),
              ),
            ),
          ],
        ),
        const SizedBox(height: AppSpacing.sm),
        ...methods.map((method) {
          final spec = _methodSpec(method);
          return _methodListTile(spec);
        }),
      ],
    );
  }

  _MethodSpec _methodSpec(String method) {
    final m = method.trim().toLowerCase();
    switch (m) {
      case 'stripe':
        return const _MethodSpec(
          name: 'Stripe',
          description: 'Credit & debit cards',
          icon: Icons.credit_card_rounded,
          color: Color(0xFF9B8FFF),
        );
      case 'paypal':
        return const _MethodSpec(
          name: 'PayPal',
          description: 'PayPal account',
          icon: Icons.account_balance_wallet_rounded,
          color: Color(0xFF4DA6E8),
        );
      case 'safepay':
        return const _MethodSpec(
          name: 'Card (Safepay)',
          description: 'Visa & Mastercard',
          icon: Icons.credit_card_rounded,
          color: Color(0xFF9B8FFF),
        );
      case 'coinbase':
        return const _MethodSpec(
          name: 'Coinbase',
          description: 'Cryptocurrency',
          icon: Icons.currency_bitcoin_rounded,
          color: Color(0xFF5B8DEF),
        );
      case 'bank':
      case 'bank_transfer':
        return const _MethodSpec(
          name: 'Bank Transfer',
          description: 'Direct bank payment',
          icon: Icons.account_balance_rounded,
          color: Color(0xFF66BB6A),
        );
      default:
        return _MethodSpec(
          name: method.trim().isEmpty ? 'Payment' : method.trim(),
          description: 'Payment method',
          icon: Icons.lock_clock_rounded,
          color: AppColors.primaryBlueLight,
        );
    }
  }

  Widget _methodListTile(_MethodSpec spec) {
    return Container(
      margin: const EdgeInsets.only(bottom: AppSpacing.xs),
      padding: const EdgeInsets.symmetric(
        horizontal: AppSpacing.md,
        vertical: AppSpacing.sm,
      ),
      decoration: BoxDecoration(
        color: AppColors.elevatedCardDark.withValues(alpha: 0.6),
        borderRadius: AppSpacing.borderRadiusMd,
        border: Border.all(color: Colors.white.withValues(alpha: 0.06)),
      ),
      child: Row(
        children: [
          Container(
            width: 44,
            height: 44,
            decoration: BoxDecoration(
              color: spec.color.withValues(alpha: 0.15),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(
                color: spec.color.withValues(alpha: 0.25),
              ),
            ),
            child: Icon(spec.icon, color: spec.color, size: 22),
          ),
          const SizedBox(width: AppSpacing.sm),
          // Name and description
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  spec.name,
                  style: AppTypography.labelLarge.copyWith(
                    color: Colors.white,
                    fontWeight: FontWeight.w700,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  spec.description,
                  style: AppTypography.bodySmall.copyWith(
                    color: Colors.white38,
                  ),
                ),
              ],
            ),
          ),
          // Status chip
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
            decoration: BoxDecoration(
              color: Colors.white.withValues(alpha: 0.05),
              borderRadius: BorderRadius.circular(6),
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                Container(
                  width: 6,
                  height: 6,
                  decoration: BoxDecoration(
                    color: AppColors.warningYellow.withValues(alpha: 0.7),
                    shape: BoxShape.circle,
                  ),
                ),
                const SizedBox(width: 4),
                Text(
                  'Soon',
                  style: AppTypography.labelSmall.copyWith(
                    color: Colors.white38,
                    fontSize: 10,
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildRequestCreditsCard() {
    return Container(
      padding: const EdgeInsets.all(AppSpacing.lg),
      decoration: BoxDecoration(
        gradient: LinearGradient(
          colors: [
            AppColors.primaryBlue.withValues(alpha: 0.1),
            AppColors.primaryBlueDark.withValues(alpha: 0.05),
          ],
          begin: Alignment.topLeft,
          end: Alignment.bottomRight,
        ),
        borderRadius: AppSpacing.borderRadiusLg,
        border: Border.all(
          color: AppColors.primaryBlue.withValues(alpha: 0.2),
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              Container(
                width: 40,
                height: 40,
                decoration: BoxDecoration(
                  color: AppColors.primaryBlue.withValues(alpha: 0.15),
                  borderRadius: BorderRadius.circular(10),
                ),
                child: const Icon(
                  Icons.bolt_rounded,
                  color: AppColors.primaryBlueLight,
                  size: 22,
                ),
              ),
              const SizedBox(width: AppSpacing.sm),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      'Buy a credit package',
                      style: AppTypography.titleSmall.copyWith(
                        color: Colors.white,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                    const SizedBox(height: 2),
                    Text(
                      'Choose a package and send a request. Our team contacts you with the payment details and adds the credits once your payment is received.',
                      style: AppTypography.bodySmall.copyWith(
                        color: Colors.white54,
                        height: 1.4,
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
          const SizedBox(height: AppSpacing.md),
          GradientButton(
            text: 'Choose a package',
            icon: Icons.shopping_bag_outlined,
            expanded: true,
            height: 48,
            onPressed: () => Navigator.of(context).pushNamed('/pricing'),
          ),
        ],
      ),
    );
  }
}

/// Credit history rows (both payment modes, plan §6.8).
extension _CreditHistory on _WalletComingSoonScreenState {
  static const Map<String, String> _typeLabels = {
    'debit': 'Search charge',
    'refund': 'Refund',
    'credit': 'Credits added',
    'bonus': 'Bonus credits',
    'promotional': 'Promotional credits',
  };

  Widget _buildHistorySection() {
    Widget body;
    if (_historyLoading && _history.isEmpty) {
      body = const Padding(
        padding: EdgeInsets.symmetric(vertical: 24),
        child: Center(child: CircularProgressIndicator()),
      );
    } else if (_historyError != null && _history.isEmpty) {
      body = Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            "We couldn't load your credit history. Your balance is not affected.",
            style: TextStyle(color: UiTokens.text, fontSize: 14),
          ),
          const SizedBox(height: 10),
          OutlinedButton(
            style: OutlinedButton.styleFrom(
              foregroundColor: UiTokens.text,
              side: const BorderSide(color: UiTokens.border),
              minimumSize: const Size(44, 44),
            ),
            onPressed: _loadHistory,
            child: const Text('Try again'),
          ),
        ],
      );
    } else if (_history.isEmpty) {
      body = const Text('No credit activity yet.',
          style: TextStyle(color: UiTokens.textSecondary, fontSize: 14));
    } else {
      final shown = _history.take(_historyShown).toList();
      body = Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          for (var i = 0; i < shown.length; i++) ...[
            if (i > 0) const Divider(height: 1, color: UiTokens.border),
            _historyRow(shown[i]),
          ],
          if (_history.length > _historyShown)
            Align(
              alignment: Alignment.centerLeft,
              child: TextButton(
                style: TextButton.styleFrom(
                    foregroundColor: UiTokens.accent, minimumSize: const Size(44, 44)),
                onPressed: _showMoreHistory,
                child: const Text('Show more'),
              ),
            ),
          if (_history.length >= 50)
            const Padding(
              padding: EdgeInsets.only(top: 8),
              child: Text('Showing your 50 most recent credit changes.',
                  style: TextStyle(color: UiTokens.textMuted, fontSize: 12)),
            ),
        ],
      );
    }

    return Container(
      padding: const EdgeInsets.all(AppSpacing.lg),
      decoration: BoxDecoration(
        color: UiTokens.card,
        borderRadius: BorderRadius.circular(UiTokens.radius),
        border: Border.all(color: UiTokens.border),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Wrap(
            crossAxisAlignment: WrapCrossAlignment.center,
            alignment: WrapAlignment.spaceBetween,
            spacing: 8,
            children: [
              Semantics(
                header: true,
                child: const Text('History',
                    style: TextStyle(
                        color: UiTokens.text, fontSize: 17, fontWeight: FontWeight.w700)),
              ),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  TextButton(
                    style: TextButton.styleFrom(
                        foregroundColor: UiTokens.accent, minimumSize: const Size(44, 44)),
                    onPressed: () =>
                        Navigator.of(context).pushNamed('/wallet-request-credits'),
                    child: const Text('Your credit requests'),
                  ),
                  IconButton(
                    tooltip: 'Refresh history',
                    style: IconButton.styleFrom(minimumSize: const Size(44, 44)),
                    onPressed: _historyLoading ? null : _loadHistory,
                    icon: const Icon(Icons.refresh_rounded, color: UiTokens.textSecondary),
                  ),
                ],
              ),
            ],
          ),
          const SizedBox(height: 4),
          body,
        ],
      ),
    );
  }

  Widget _historyRow(Map<String, dynamic> tx) {
    final rawAmount = tx['amount'];
    final amount =
        rawAmount is num ? rawAmount.toInt() : int.tryParse('${rawAmount ?? ''}') ?? 0;
    final type = '${tx['transaction_type'] ?? tx['type'] ?? ''}'.trim();
    final reason = '${tx['reason'] ?? tx['description'] ?? ''}'.trim();
    final typeLabel =
        _typeLabels[type] ?? (amount >= 0 ? 'Credits added' : 'Credits used');
    final description = reason.isEmpty || reason == 'null' ? typeLabel : reason;
    final rawAfter = tx['balance_after'];
    final balanceAfter =
        rawAfter is num ? rawAfter.toInt() : int.tryParse('${rawAfter ?? ''}');
    final jobId = '${tx['job_id'] ?? ''}'.trim();
    final positive = amount > 0;
    final sign = positive ? '+' : (amount < 0 ? '−' : '');
    final amountText = '$sign${formatCount(amount.abs())}';

    final row = Padding(
      padding: const EdgeInsets.symmetric(vertical: 10),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(description,
                    style: const TextStyle(
                        color: UiTokens.text, fontSize: 14, fontWeight: FontWeight.w600)),
                const SizedBox(height: 2),
                Text(
                  [
                    formatServerDateTime(tx['created_at']),
                    if (type == 'refund' && description != typeLabel) 'Refund',
                    if (balanceAfter != null) 'Balance after: ${formatCount(balanceAfter)}',
                  ].join(' · '),
                  style: const TextStyle(color: UiTokens.textSecondary, fontSize: 12.5),
                ),
              ],
            ),
          ),
          const SizedBox(width: 12),
          Text(
            amountText,
            semanticsLabel: positive
                ? 'plus ${amount.abs()} credits'
                : 'minus ${amount.abs()} credits',
            style: TextStyle(
              color: positive ? UiTokens.completedFg : UiTokens.text,
              fontSize: 15,
              fontWeight: FontWeight.w700,
            ),
          ),
        ],
      ),
    );
    if (jobId.isEmpty || jobId == 'null') return row;
    return Tooltip(
      message: 'Open this search',
      child: InkWell(
        onTap: () =>
            Navigator.of(context).pushNamed('/searches/${Uri.encodeComponent(jobId)}'),
        child: row,
      ),
    );
  }
}

class _MethodSpec {
  final String name;
  final String description;
  final IconData icon;
  final Color color;

  const _MethodSpec({
    required this.name,
    this.description = '',
    required this.icon,
    required this.color,
  });
}
