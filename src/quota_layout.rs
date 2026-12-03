//! Pure ordering logic for the quota cards, kept platform-neutral so its
//! regression tests run on every development machine.
use crate::language::Language;
use crate::quota::{ProviderId, ProviderQuota};
use eframe::egui;
use std::collections::HashSet;

/// Threshold at or below which an inactive AGY account counts as replaced/drained
/// (matches the 2% AGY auto-switch drain threshold).
pub(crate) const REPLACED_AGY_WEEKLY_THRESHOLD_PCT: u8 = 2;

/// Returns true when `quota` is any inactive/standby AGY account card
/// (healthy reserve waiting to take over or already replaced/drained).
pub(crate) fn is_standby_agy_account(quota: &ProviderQuota) -> bool {
    quota.id == ProviderId::Agy && !quota.is_active_account
}

/// Returns true when `quota` is an inactive AGY account whose weekly budget is
/// drained to `<= 2%`, i.e. an already replaced/standby-exhausted account card.
pub(crate) fn is_replaced_agy_account(quota: &ProviderQuota) -> bool {
    is_standby_agy_account(quota)
        && quota
            .week_percent
            .is_some_and(|pct| pct <= REPLACED_AGY_WEEKLY_THRESHOLD_PCT)
}

/// Stable toggle key for manually expanding a collapsed standby/replaced AGY card.
pub(crate) fn replaced_account_toggle_key(quota: &ProviderQuota) -> Option<String> {
    if !is_standby_agy_account(quota) {
        return None;
    }
    Some(
        quota
            .account_id
            .clone()
            .or_else(|| quota.account_label.clone())
            .unwrap_or_else(|| "agy_standby_default".to_string()),
    )
}

/// Toggle manual expansion state for a standby/replaced AGY account card.
/// Returns `true` if the card is now expanded, `false` if collapsed.
pub(crate) fn toggle_replaced_account_expanded(
    expanded: &mut HashSet<String>,
    quota: &ProviderQuota,
) -> bool {
    let Some(key) = replaced_account_toggle_key(quota) else {
        return false;
    };
    if expanded.contains(&key) {
        expanded.remove(&key);
        false
    } else {
        expanded.insert(key);
        true
    }
}

/// Effective minimized state of a quota card:
/// - Inactive/standby AGY accounts (`!is_active_account`, both healthy Reserve
///   and drained Replaced) are collapsed by default to save vertical space
///   (even if `minimize_depleted` is false), and expand when clicked.
/// - All other cards follow the existing `minimize_depleted && provider_is_throttled()` rule.
pub(crate) fn card_is_minimized(
    quota: &ProviderQuota,
    minimize_depleted: bool,
    expanded_replaced: &HashSet<String>,
) -> bool {
    if is_standby_agy_account(quota) {
        return !replaced_account_toggle_key(quota)
            .is_some_and(|key| expanded_replaced.contains(&key));
    }
    minimize_depleted && quota.provider_is_throttled()
}

/// Localized badge label for an inactive AGY account card:
/// "Abgelöst"/"Replaced" when drained (`<= 2%`), otherwise "Reserve"/"Standby".
pub(crate) fn standby_badge_label(quota: &ProviderQuota, language: Language) -> &'static str {
    if is_replaced_agy_account(quota) {
        language.text("Abgelöst", "Replaced")
    } else {
        language.text("Reserve", "Standby")
    }
}

/// Remove keys from `expanded` for accounts that are no longer standby (e.g.
/// after becoming active via auto-switch / FEFO), so a future standby cycle
/// starts collapsed again by default.
pub(crate) fn prune_expanded_replaced(
    expanded: &mut HashSet<String>,
    providers: &[ProviderQuota],
) {
    if expanded.is_empty() {
        return;
    }
    let active_standby: HashSet<String> = providers
        .iter()
        .filter_map(replaced_account_toggle_key)
        .collect();
    expanded.retain(|key| active_standby.contains(key));
}

/// Stable per-provider slot for egui widget ids (ProviderId is not Hash).
pub(crate) fn provider_slot(provider: ProviderId) -> u8 {
    match provider {
        ProviderId::Glm => 0,
        ProviderId::Agy => 1,
        ProviderId::Codex => 2,
        ProviderId::Claude => 3,
        ProviderId::Qwen => 4,
    }
}

/// Sort visible quota cards into the persisted display order. Providers
/// missing from the order keep their snapshot order at the end. Within a
/// multi-account provider group, the active account always stays on top,
/// followed by healthy reserve accounts, followed by throttled/drained ones.
pub(crate) fn apply_quota_order(providers: &mut [ProviderQuota], order: &[ProviderId]) {
    providers.sort_by_key(|quota| {
        (
            order
                .iter()
                .position(|provider| *provider == quota.id)
                .unwrap_or(order.len()),
            !quota.is_active_account,
            quota.provider_is_throttled(),
        )
    });
}

/// Stable egui widget id per visible card. One provider can show several
/// account cards, so the account slot is part of the identity.
pub(crate) fn card_widget_id(provider: ProviderId, account_id: Option<&str>) -> egui::Id {
    egui::Id::new(("quota_card", provider_slot(provider), account_id))
}

/// Move `provider` so it lands at `visible_index` among `visible`. `visible`
/// lists one entry per visible card without the dragged provider, so a
/// provider with several account cards appears several times in a row. The
/// order itself keeps one entry per provider: a drop inside such a group snaps
/// behind the whole group, and a drop past the last card lands behind the last
/// card's group. The target anchor is resolved only after the dragged provider
/// has been removed, so positions below its old slot do not shift.
pub(crate) fn reorder_quota_order(
    order: &mut Vec<ProviderId>,
    provider: ProviderId,
    visible: &[ProviderId],
    visible_index: usize,
) {
    if visible.is_empty() {
        return;
    }
    order.retain(|entry| *entry != provider);
    let order_index = if visible_index >= visible.len() {
        visible
            .last()
            .and_then(|last| order.iter().position(|entry| *entry == *last))
            .map(|index| index + 1)
            .unwrap_or(order.len())
    } else {
        let target = visible[visible_index];
        let target_index = order
            .iter()
            .position(|entry| *entry == target)
            .unwrap_or(order.len());
        let inside_group = visible_index > 0 && visible[visible_index - 1] == target;
        if inside_group {
            target_index + 1
        } else {
            target_index
        }
    };
    let insert_at = order_index.min(order.len());
    order.insert(insert_at, provider);
}

/// The reset that ends a provider's depletion, for the minimized card row:
/// a drained weekly budget is the real blocker, otherwise the session reset.
/// Standby/replaced AGY accounts also surface their weekly reset on the compact row.
pub(crate) fn minimized_reset(quota: &ProviderQuota) -> Option<(&str, bool)> {
    if is_standby_agy_account(quota) {
        return quota
            .week_reset
            .as_deref()
            .map(|reset| (reset, false))
            .or_else(|| quota.five_hour_reset.as_deref().map(|reset| (reset, true)));
    }
    if !quota.provider_is_throttled() {
        return None;
    }
    if quota.id == ProviderId::Codex {
        if quota.week_is_throttled() {
            return quota.week_reset.as_deref().map(|reset| (reset, false));
        }
        if quota.five_hour_is_throttled() {
            return quota.five_hour_reset.as_deref().map(|reset| (reset, true));
        }
        if quota.explicit_provider_throttle {
            // AppServer reports `is_throttled: true` without per-window lock flags.
            // When exactly one window is genuinely at 0% (not a <100% rounded value),
            // surface its reset instead of leaving the collapsed card completely blank.
            let week_empty =
                quota.week_percent == Some(0) && quota.week_consumed_pct.is_none_or(|c| c >= 100.0);
            let five_h_empty = quota.five_hour_percent == Some(0);
            if week_empty && !five_h_empty {
                return quota.week_reset.as_deref().map(|reset| (reset, false));
            }
            if five_h_empty && !week_empty {
                return quota.five_hour_reset.as_deref().map(|reset| (reset, true));
            }
            return None;
        }
        return None;
    }
    if quota.week_percent == Some(0) {
        quota.week_reset.as_deref().map(|reset| (reset, false))
    } else {
        quota.five_hour_reset.as_deref().map(|reset| (reset, true))
    }
}

/// Picks the reset text of a minimized card row so it stays short of the status LED.
/// The full text is used when it fits. Otherwise the part before the first " ("
/// (the date suffix) is used. The caller clips whatever still exceeds the space.
pub(crate) fn fit_reset_text(full: &str, available: f32, measure: impl Fn(&str) -> f32) -> String {
    if measure(full) <= available {
        return full.to_string();
    }
    match full.find(" (") {
        Some(index) => full[..index].to_string(),
        None => full.to_string(),
    }
}

/// Picks a non-overlapping `(left, right)` footer text pair for a limit block row.
/// Tries full texts first, then compacts the verbose pool-coverage suffix, then drops
/// the parenthesized date suffix on the left reset text, and finally drops the pool
/// suffix if space is still tight. Callers should still clip `right` at `left + gap`.
pub(crate) fn fit_footer_pair(
    left: &str,
    right: &str,
    total_width: f32,
    gap: f32,
    measure: impl Fn(&str) -> f32,
) -> (String, String) {
    let fits = |l: &str, r: &str| {
        if r.is_empty() {
            true
        } else {
            measure(l) + gap + measure(r) <= total_width
        }
    };

    if fits(left, right) {
        return (left.to_string(), right.to_string());
    }

    let right_compact = right
        .replace("Pool deckt bis Refill", "Pool deckt")
        .replace("pool covers until refill", "pool covers");
    if fits(left, &right_compact) {
        return (left.to_string(), right_compact);
    }

    let left_short = match left.find(" (") {
        Some(index) => &left[..index],
        None => left,
    };
    if fits(left_short, &right_compact) {
        return (left_short.to_string(), right_compact);
    }

    let right_base = right
        .split(" · Pool deckt")
        .next()
        .and_then(|s| s.split(" · pool covers").next())
        .unwrap_or(right);
    (left_short.to_string(), right_base.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn order() -> Vec<ProviderId> {
        vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Codex]
    }

    #[test]
    fn apply_quota_order_sorts_by_persisted_order_and_appends_unknown() {
        let glm = ProviderQuota::new(ProviderId::Glm, "GLM", "Z.ai", None, None, Some(90), Some("01.10.".into()));
        let agy = ProviderQuota::new(ProviderId::Agy, "AGY", "Google", Some(73), Some("19:45".into()), Some(85), Some("137h".into()));
        let codex = ProviderQuota::new(ProviderId::Codex, "Codex", "OpenAI", Some(20), Some("22:00".into()), Some(58), Some("30.10.".into()));
        let mut providers = vec![glm, agy, codex];

        apply_quota_order(&mut providers, &[ProviderId::Codex, ProviderId::Glm]);
        assert_eq!(
            providers.iter().map(|quota| quota.id).collect::<Vec<_>>(),
            vec![ProviderId::Codex, ProviderId::Glm, ProviderId::Agy]
        );
    }

    #[test]
    fn apply_quota_order_places_drained_multi_account_card_below_active_card() {
        let mut leipzig = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Antigravity",
            None,
            None,
            Some(0),
            Some("30.11. (21:03)".into()),
        );
        leipzig.account_id = Some("acc2".into());
        leipzig.account_label = Some("leipzig".into());
        leipzig.is_active_account = false;

        let mut privat = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Antigravity",
            Some(85),
            Some("17:12".into()),
            Some(96),
            Some("02.12. (12:12)".into()),
        );
        privat.account_id = Some("acc1".into());
        privat.account_label = Some("privat".into());
        privat.is_active_account = true;

        let glm = ProviderQuota::new(
            ProviderId::Glm,
            "GLM",
            "Z.ai",
            Some(54),
            Some("16:32".into()),
            Some(98),
            Some("01.12. (16:34)".into()),
        );

        let mut providers = vec![leipzig, privat, glm];
        apply_quota_order(&mut providers, &[ProviderId::Agy, ProviderId::Glm]);

        let labels: Vec<Option<&str>> = providers
            .iter()
            .map(|quota| quota.account_label.as_deref())
            .collect();
        assert_eq!(labels, vec![Some("privat"), Some("leipzig"), None]);
    }

    #[test]
    fn drop_on_own_slot_keeps_the_order_unchanged() {
        let visible_without = vec![ProviderId::Claude, ProviderId::Agy, ProviderId::Codex];
        let mut full = order();
        // GLM dropped onto its own slot: the marker aims between Claude and Agy.
        reorder_quota_order(&mut full, ProviderId::Glm, &visible_without, 1);
        assert_eq!(full, order());
    }

    #[test]
    fn downward_drop_lands_exactly_at_the_marker() {
        let visible_without = vec![ProviderId::Glm, ProviderId::Agy, ProviderId::Codex];
        let mut full = order();
        // Claude dropped between Agy and Codex (in front of Codex).
        reorder_quota_order(&mut full, ProviderId::Claude, &visible_without, 2);
        assert_eq!(
            full,
            vec![ProviderId::Glm, ProviderId::Agy, ProviderId::Claude, ProviderId::Codex]
        );
    }

    #[test]
    fn upward_drop_moves_the_provider_before_the_target() {
        let visible_without = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy];
        let mut full = order();
        // Codex dropped in front of GLM.
        reorder_quota_order(&mut full, ProviderId::Codex, &visible_without, 1);
        assert_eq!(
            full,
            vec![ProviderId::Claude, ProviderId::Codex, ProviderId::Glm, ProviderId::Agy]
        );
    }

    #[test]
    fn drop_at_the_end_appends_after_the_last_visible_card() {
        let visible_without = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy];
        let mut full = order();
        reorder_quota_order(&mut full, ProviderId::Codex, &visible_without, visible_without.len());
        assert_eq!(
            full,
            vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Codex]
        );
    }

    #[test]
    fn minimized_reset_prefers_the_weekly_blocker() {
        let week_depleted = ProviderQuota::new(
            ProviderId::Claude,
            "Claude",
            "Anthropic",
            Some(100),
            Some("21:00".into()),
            Some(0),
            Some("31.10. (02:08)".into()),
        );
        assert_eq!(
            minimized_reset(&week_depleted),
            Some(("31.10. (02:08)", false))
        );

        let session_depleted = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Antigravity",
            Some(0),
            Some("16:34".into()),
            Some(73),
            Some("137h".into()),
        );
        assert_eq!(minimized_reset(&session_depleted), Some(("16:34", true)));

        let healthy = ProviderQuota::new(
            ProviderId::Glm,
            "GLM",
            "Z.ai",
            Some(90),
            Some("16:41".into()),
            Some(85),
            Some("01.10.".into()),
        );
        assert_eq!(minimized_reset(&healthy), None);
    }

    #[test]
    fn minimized_codex_explicit_throttle_shows_reset_only_for_unambiguous_empty_window() {
        // Explicit provider throttle with week == 0% and five_hour > 0%: week is the sole empty window.
        let mut codex = ProviderQuota::new(
            ProviderId::Codex,
            "Codex",
            "OpenAI",
            Some(40),
            Some("16:34".into()),
            Some(0),
            Some("25.11. (12:00)".into()),
        );
        codex.week_confirmed_exhausted = false;
        codex.five_hour_confirmed_exhausted = false;
        codex.explicit_provider_throttle = true;
        codex.is_throttled = true;
        assert_eq!(minimized_reset(&codex), Some(("25.11. (12:00)", false)));

        // Neither window at 0% (ambiguous provider throttle): still hides reset.
        codex.week_percent = Some(15);
        assert_eq!(minimized_reset(&codex), None);

        // Confirmed 5h exhaustion still shows 5h reset.
        codex.explicit_provider_throttle = false;
        codex.five_hour_confirmed_exhausted = true;
        assert_eq!(minimized_reset(&codex), Some(("16:34", true)));
    }

    #[test]
    fn minimized_codex_with_confirmed_week_lock_and_explicit_throttle_shows_week_reset() {
        let mut codex = ProviderQuota::new(
            ProviderId::Codex,
            "Codex",
            "OpenAI",
            Some(100),
            Some("22:53".into()),
            Some(0),
            Some("02.12. (15:27)".into()),
        );
        codex.week_confirmed_exhausted = true;
        codex.five_hour_confirmed_exhausted = false;
        codex.explicit_provider_throttle = true;
        codex.is_throttled = true;
        assert_eq!(minimized_reset(&codex), Some(("02.12. (15:27)", false)));
    }

    fn agy_account_card(account: &str) -> ProviderQuota {
        let mut card = ProviderQuota::new(ProviderId::Agy, "AGY", "Antigravity", Some(40), None, Some(70), None);
        card.account_id = Some(account.to_string());
        card
    }

    #[test]
    fn drop_between_two_account_cards_snaps_behind_the_whole_group() {
        let visible_without = vec![ProviderId::Glm, ProviderId::Agy, ProviderId::Agy, ProviderId::Codex];
        let mut full = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Codex];
        // Claude dropped between the two AGY cards.
        reorder_quota_order(&mut full, ProviderId::Claude, &visible_without, 2);
        assert_eq!(
            full,
            vec![ProviderId::Glm, ProviderId::Agy, ProviderId::Claude, ProviderId::Codex]
        );
    }

    #[test]
    fn drop_in_front_of_an_account_group_lands_exactly_before_it() {
        let visible_without = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Agy];
        let mut full = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Codex];
        // Codex dropped in front of the first AGY card.
        reorder_quota_order(&mut full, ProviderId::Codex, &visible_without, 2);
        assert_eq!(
            full,
            vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Codex, ProviderId::Agy]
        );
    }

    #[test]
    fn drop_past_the_last_account_card_appends_after_the_group() {
        let visible_without = vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Agy];
        let mut full = vec![ProviderId::Codex, ProviderId::Claude, ProviderId::Glm, ProviderId::Agy];
        reorder_quota_order(&mut full, ProviderId::Codex, &visible_without, visible_without.len());
        assert_eq!(
            full,
            vec![ProviderId::Claude, ProviderId::Glm, ProviderId::Agy, ProviderId::Codex]
        );
    }

    #[test]
    fn account_cards_keep_their_slot_order_and_distinct_widget_ids() {
        let mut providers = vec![agy_account_card("acc1"), agy_account_card("acc2")];
        apply_quota_order(&mut providers, &[ProviderId::Agy]);
        assert_eq!(
            providers.iter().map(|quota| quota.account_id.clone()).collect::<Vec<_>>(),
            vec![Some("acc1".to_string()), Some("acc2".to_string())]
        );
        assert_ne!(
            card_widget_id(ProviderId::Agy, Some("acc1")),
            card_widget_id(ProviderId::Agy, Some("acc2"))
        );
        assert_ne!(
            card_widget_id(ProviderId::Agy, Some("acc1")),
            card_widget_id(ProviderId::Agy, None)
        );
    }

    #[test]
    fn reset_text_keeps_the_full_form_when_it_fits() {
        let full = "Reset in ~4d 13h (25.11. 00:29)";
        assert_eq!(fit_reset_text(full, 400.0, |text| text.len() as f32 * 6.0), full);
    }

    #[test]
    fn reset_text_drops_the_date_suffix_when_the_space_is_short() {
        let full = "Reset in ~4d 13h (25.11. 00:29)";
        assert_eq!(
            fit_reset_text(full, 120.0, |text| text.len() as f32 * 6.0),
            "Reset in ~4d 13h"
        );
    }

    #[test]
    fn reset_text_without_a_date_suffix_stays_whole_for_the_clip() {
        assert_eq!(
            fit_reset_text("Reset in 3h", 10.0, |text| text.len() as f32 * 6.0),
            "Reset in 3h"
        );
    }

    #[test]
    fn provider_slots_are_unique() {
        let slots = [
            provider_slot(ProviderId::Glm),
            provider_slot(ProviderId::Agy),
            provider_slot(ProviderId::Codex),
            provider_slot(ProviderId::Claude),
            provider_slot(ProviderId::Qwen),
        ];
        for (index, slot) in slots.iter().enumerate() {
            assert_eq!(*slot, index as u8);
        }
    }

    #[test]
    fn replaced_agy_account_collapses_by_default_and_toggles_on_click() {
        let mut replaced = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Google",
            Some(100),
            Some("19:00".into()),
            Some(2),
            Some("30.11. (08:00)".into()),
        );
        replaced.account_id = Some("acc_leipzig".into());
        replaced.account_label = Some("leipzig".into());
        replaced.is_active_account = false;

        let mut expanded = HashSet::new();
        assert!(is_replaced_agy_account(&replaced));
        assert!(card_is_minimized(&replaced, false, &expanded));
        assert!(card_is_minimized(&replaced, true, &expanded));
        assert_eq!(minimized_reset(&replaced), Some(("30.11. (08:00)", false)));
        assert_eq!(standby_badge_label(&replaced, Language::German), "Abgelöst");
        assert_eq!(standby_badge_label(&replaced, Language::English), "Replaced");

        // Click expands the replaced card
        assert!(toggle_replaced_account_expanded(&mut expanded, &replaced));
        assert!(!card_is_minimized(&replaced, false, &expanded));
        assert!(!card_is_minimized(&replaced, true, &expanded));

        // Second click collapses it again
        assert!(!toggle_replaced_account_expanded(&mut expanded, &replaced));
        assert!(card_is_minimized(&replaced, false, &expanded));

        // Expand again, then simulate FEFO switch-back (active + refilled):
        // prune_expanded_replaced drops the stale key so a later standby cycle starts collapsed.
        assert!(toggle_replaced_account_expanded(&mut expanded, &replaced));
        let mut reactivated = replaced.clone();
        reactivated.is_active_account = true;
        reactivated.week_percent = Some(100);
        prune_expanded_replaced(&mut expanded, &[reactivated]);
        assert!(expanded.is_empty());
        assert!(card_is_minimized(&replaced, false, &expanded));
    }

    #[test]
    fn active_agy_stays_expanded_while_healthy_reserve_collapses_with_toggle() {
        let mut active_low = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Google",
            Some(20),
            Some("19:00".into()),
            Some(1),
            Some("30.11.".into()),
        );
        active_low.account_id = Some("acc_privat".into());
        active_low.is_active_account = true;

        let mut standby_healthy = ProviderQuota::new(
            ProviderId::Agy,
            "AGY",
            "Google",
            Some(100),
            Some("19:00".into()),
            Some(95),
            Some("01.12.".into()),
        );
        standby_healthy.account_id = Some("acc_backup".into());
        standby_healthy.is_active_account = false;

        let mut expanded = HashSet::new();
        assert!(!is_standby_agy_account(&active_low));
        assert!(!card_is_minimized(&active_low, false, &expanded));

        assert!(is_standby_agy_account(&standby_healthy));
        assert!(!is_replaced_agy_account(&standby_healthy));
        assert!(card_is_minimized(&standby_healthy, false, &expanded));
        assert_eq!(standby_badge_label(&standby_healthy, Language::German), "Reserve");
        assert_eq!(standby_badge_label(&standby_healthy, Language::English), "Standby");
        assert_eq!(minimized_reset(&standby_healthy), Some(("01.12.", false)));

        // Click toggles healthy reserve open and closed
        assert!(toggle_replaced_account_expanded(&mut expanded, &standby_healthy));
        assert!(!card_is_minimized(&standby_healthy, false, &expanded));
        assert!(!toggle_replaced_account_expanded(&mut expanded, &standby_healthy));
        assert!(card_is_minimized(&standby_healthy, false, &expanded));
    }

    #[test]
    fn footer_pair_compacts_pool_suffix_and_reset_date_before_collision() {
        let left = "Reset in ~3d 2h (03.12. 13:12)";
        let right = "Pace: 1.71x · -3d Defizit · Pool deckt bis Refill";
        let measure = |text: &str| text.chars().count() as f32 * 6.0;

        // Wide enough for both full texts.
        assert_eq!(
            fit_footer_pair(left, right, 600.0, 8.0, measure),
            (left.to_string(), right.to_string())
        );

        // Tighter: compacts "Pool deckt bis Refill" -> "Pool deckt" first.
        assert_eq!(
            fit_footer_pair(left, right, 430.0, 8.0, measure),
            (
                left.to_string(),
                "Pace: 1.71x · -3d Defizit · Pool deckt".to_string()
            )
        );

        // Typical 3-account card width: drops left date suffix while keeping compact pool hint.
        assert_eq!(
            fit_footer_pair(left, right, 360.0, 8.0, measure),
            (
                "Reset in ~3d 2h".to_string(),
                "Pace: 1.71x · -3d Defizit · Pool deckt".to_string()
            )
        );

        // Very narrow: drops pool suffix too so left and right still fit cleanly.
        assert_eq!(
            fit_footer_pair(left, right, 260.0, 8.0, measure),
            (
                "Reset in ~3d 2h".to_string(),
                "Pace: 1.71x · -3d Defizit".to_string()
            )
        );
    }
}
