"""Streamlit dashboard for reseller-ai (storefront dropshipping control center).

Run from ``reseller-ai/``:
    streamlit run dashboard/app.py

Safety:
    - Daily orchestrator runs in dry-run mode and waits for owner approval.
    - No money is spent and no live storefront prices change without an explicit button click.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure repository root is importable when launched via ``streamlit run dashboard/app.py``.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import streamlit as st

from ads.service import approve_ad_campaign
from agents.orchestrator import resolve_price_alert, run_daily_cycle
from agents.weekly_report import generate_weekly_report
from dashboard.data import get_dashboard_snapshot
from data.database import SessionLocal, init_db
from discovery import (
    CandidateCreateRequest,
    create_candidate,
    export_shopify_csv,
    export_woocommerce_csv,
    generate_discovery_keywords,
    get_feedback_learning_summary,
    handle_candidate_decision,
    list_candidates,
    list_discovery_keywords,
    publish_draft_listing,
    score_pending_candidates,
    send_daily_alerts,
)
from services.channel_planner import review_channel_plan


def _render_overview(snapshot) -> None:
    report = snapshot.report
    st.subheader(f"Overview ({snapshot.window_days} days)")
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Revenue", f"₹{report.revenue_inr:,.2f}")
    c2.metric("True Profit", f"₹{report.true_profit_after_returns_and_ads_inr:,.2f}")
    c3.metric("Total Orders", str(report.total_orders))
    c4.metric("Return / RTO Rate", f"{report.return_rate_pct:.1f}%")
    cpp_label = (
        f"₹{report.cost_per_purchase_inr:,.2f}"
        if report.cost_per_purchase_inr is not None
        else "N/A"
    )
    c5.metric("Cost / Purchase", cpp_label)
    c6.metric("Price Alerts", str(len(report.supplier_price_alerts)))

    st.caption(
        f"Delivered: {report.delivered_orders} | Returned/RTO: {report.returned_or_rto_orders} "
        f"| Ad Spend: ₹{report.total_ad_spend_inr:,.2f} | Ad Purchases: {report.total_ad_purchases}"
    )

    col_best, col_worst = st.columns(2)
    with col_best:
        st.markdown("### Best Products")
        if report.best_products:
            best_rows = [r.model_dump() for r in report.best_products]
            st.dataframe(best_rows, use_container_width=True, hide_index=True)
            st.bar_chart({r.title: r.true_profit_inr for r in report.best_products})
        else:
            st.info("No orders recorded in this window yet.")

    with col_worst:
        st.markdown("### Worst Products")
        if report.worst_products:
            worst_rows = [r.model_dump() for r in report.worst_products]
            st.dataframe(worst_rows, use_container_width=True, hide_index=True)
            st.bar_chart({r.title: r.true_profit_inr for r in report.worst_products})
        else:
            st.info("No underperforming products flagged in this window.")


def _render_funnel_and_segments(snapshot) -> None:
    report = snapshot.report
    st.subheader("Funnel Drop-Off")
    funnel = report.funnel
    if funnel.steps:
        step_rows = [s.model_dump() for s in funnel.steps]
        st.dataframe(step_rows, use_container_width=True, hide_index=True)
        st.bar_chart({s.step: s.count for s in funnel.steps})
        if funnel.biggest_drop_off_step:
            st.warning(
                f"Biggest drop-off: **{funnel.biggest_drop_off_step}** "
                f"({funnel.biggest_drop_off_pct or 0.0:.1f}% drop)."
            )
    else:
        st.info("No funnel events recorded yet.")

    st.subheader("Visitor Segment Insights")
    seg_report = report.segments
    st.caption(seg_report.privacy_note)
    if seg_report.segment_counts:
        count_rows = [
            {
                "segment": seg_name,
                "sessions": cnt,
                "share_pct": round((cnt / seg_report.total_sessions) * 100.0, 1)
                if seg_report.total_sessions > 0
                else 0.0,
            }
            for seg_name, cnt in seg_report.segment_counts.items()
        ]
        st.dataframe(count_rows, use_container_width=True, hide_index=True)
        st.bar_chart({r["segment"]: r["sessions"] for r in count_rows})
    if seg_report.sessions:
        sess_rows = [
            {
                "session_id": s.session_id,
                "segment": s.segment,
                "products_viewed": s.products_viewed,
                "purchased": s.purchased,
                "recommended_response": s.recommended_response.response_key,
                "response_source": s.response_source,
            }
            for s in seg_report.sessions
        ]
        st.dataframe(sess_rows, use_container_width=True, hide_index=True)
    elif not seg_report.segment_counts:
        st.info("No visitor segment activity recorded yet.")


def _render_approvals_and_alerts(snapshot) -> None:
    st.subheader("Supplier Price Alerts")
    alerts = snapshot.report.supplier_price_alerts
    if not alerts:
        st.success("No active supplier price alerts.")
    for alert in alerts:
        with st.container(border=True):
            st.markdown(
                f"**{alert.title}** (Listing #{alert.listing_id}) — "
                f"Listed: ₹{alert.listed_price_inr:,.2f} | Supplier cost: ₹{alert.supplier_cost_inr:,.2f}"
            )
            a_col1, a_col2 = st.columns(2)
            if a_col1.button(
                "Approve Recalculated Price",
                key=f"approve_alert_{alert.listing_id}",
                type="primary",
            ):
                with SessionLocal() as db:
                    res = resolve_price_alert(db, alert.listing_id, approve_new_price=True)
                st.success(
                    f"Updated listing #{res.listing_id} from ₹{res.old_listed_price_inr} "
                    f"to ₹{res.new_listed_price_inr}."
                )
                st.rerun()
            if a_col2.button(
                "Dismiss Alert (Keep Price)",
                key=f"dismiss_alert_{alert.listing_id}",
            ):
                with SessionLocal() as db:
                    resolve_price_alert(db, alert.listing_id, approve_new_price=False)
                st.info(f"Dismissed price alert on listing #{alert.listing_id}.")
                st.rerun()

    st.subheader(f"Pending Approvals Queue ({snapshot.approvals.total_pending})")
    if not snapshot.approvals.items:
        st.success("Nothing waiting for approval.")
        return

    for item in snapshot.approvals.items:
        with st.container(border=True):
            st.markdown(f"**[{item.item_type}] {item.title}**")
            st.caption(f"{item.summary}  |  Created: {item.created_at or 'N/A'}")
            if item.item_type == "channel_plan":
                b1, b2 = st.columns(2)
                if b1.button("Approve Plan", key=f"approve_plan_{item.entity_id}", type="primary"):
                    with SessionLocal() as db:
                        review_channel_plan(db, item.entity_id, decision="approved")
                    st.success(f"Approved channel plan #{item.entity_id}.")
                    st.rerun()
                if b2.button("Reject Plan", key=f"reject_plan_{item.entity_id}"):
                    with SessionLocal() as db:
                        review_channel_plan(db, item.entity_id, decision="rejected")
                    st.info(f"Rejected channel plan #{item.entity_id}.")
                    st.rerun()
            elif item.item_type == "ad_campaign":
                if st.button(
                    "Approve Ad Campaign (Dry-Run Safe)",
                    key=f"approve_ad_{item.entity_id}",
                    type="primary",
                ):
                    with SessionLocal() as db:
                        approve_ad_campaign(db, item.entity_id, dry_run=True)
                    st.success(f"Approved ad campaign #{item.entity_id} in dry-run mode.")
                    st.rerun()
            elif item.item_type == "content_draft":
                st.caption("Review draft copy in the API (/content/variants) before publishing.")


def _render_orchestrator_and_report() -> None:
    st.subheader("Daily Orchestrator (Safe Dry-Run)")
    st.write(
        "Runs relevance refresh → supplier price/stock check → price recalculation → "
        "scoring → top 5 picks → content drafting → channel & ad proposals, "
        "then **waits for your approval**. Never spends money or edits live prices."
    )
    top_n = st.number_input("Top products to pick", min_value=1, max_value=10, value=5, step=1)
    if st.button("Run Daily Orchestrator (Dry-Run)", type="primary"):
        with SessionLocal() as db:
            res = run_daily_cycle(db, top_n=int(top_n))
        st.success(
            f"Run complete ({res.run_date}) — picked {len(res.top_picks)} product(s), "
            f"channel plan #{res.proposed_channel_plan_id}, "
            f"{len(res.proposed_ad_campaign_ids)} dry-run ad draft(s). Waiting for approval."
        )
        if res.warnings:
            for warn in res.warnings:
                st.warning(warn)
        st.json(res.model_dump(mode="json"))

    st.divider()
    st.subheader("Weekly Report (What Worked, Failed & Next Steps)")
    report_days = st.selectbox("Report window (days)", options=[7, 14, 30], index=0)
    if st.button("Generate & Log Weekly Report"):
        with SessionLocal() as db:
            rep = generate_weekly_report(db, days=int(report_days), log_decision=True)
        st.session_state["latest_weekly_report"] = rep.model_dump(mode="json")

    cached_rep = st.session_state.get("latest_weekly_report")
    if cached_rep is None:
        with SessionLocal() as db:
            cached_rep = generate_weekly_report(
                db, days=int(report_days), log_decision=False
            ).model_dump(mode="json")

    r1, r2, r3 = st.columns(3)
    with r1:
        st.markdown("#### What Worked")
        for line in cached_rep["what_worked"]:
            st.success(line)
    with r2:
        st.markdown("#### What Failed")
        for line in cached_rep["what_failed"]:
            st.error(line)
    with r3:
        st.markdown("#### What To Do Next")
        for line in cached_rep["what_to_do_next"]:
            st.info(line)


def _render_discovery() -> None:
    st.subheader("Discovery Keywords & Demand Gaps")
    k_col1, k_col2 = st.columns([3, 1])
    with k_col2:
        if st.button("Generate Daily Keywords", type="primary"):
            with SessionLocal() as db:
                res = generate_discovery_keywords(db)
            st.success(
                f"Generated {res.total_keywords} keyword(s) "
                f"({res.rising_without_candidates} rising gap(s) with no candidates)."
            )
            st.rerun()

    with SessionLocal() as db:
        keywords = list_discovery_keywords(db, limit=50)
        candidates = list_candidates(db, limit=100)
        learning = get_feedback_learning_summary(db)
        shopify_csv = export_shopify_csv(db)
        woo_csv = export_woocommerce_csv(db)

    with k_col1:
        if keywords:
            st.dataframe(
                [k.model_dump() for k in keywords],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No discovery keywords yet. Click 'Generate Daily Keywords' to populate from the Indian calendar & Trends.")

    st.divider()
    st.subheader("Candidate Queue (User-Initiated Intake)")
    with st.expander("Add a candidate manually (paste from a Meesho page)"):
        with st.form("manual_candidate_form"):
            f1, f2, f3 = st.columns(3)
            c_name = f1.text_input("Product Name *")
            c_cat = f2.text_input("Category *", value="kurtis")
            c_price = f3.number_input("Supplier Price (INR) *", min_value=1.0, value=250.0, step=10.0)
            f4, f5, f6 = st.columns(3)
            c_rating = f4.number_input("Rating (0-5)", min_value=0.0, max_value=5.0, value=4.2, step=0.1)
            c_reviews = f5.number_input("Review Count", min_value=0, value=50, step=10)
            c_sizes = f6.text_input("Sizes", placeholder="S, M, L, XL")
            c_url = st.text_input("Meesho Product URL")
            c_img = st.text_input("Image URL")
            if st.form_submit_button("Add Candidate"):
                if not c_name.strip():
                    st.error("Product name is required.")
                else:
                    with SessionLocal() as db:
                        created = create_candidate(
                            db,
                            CandidateCreateRequest(
                                name=c_name.strip(),
                                category=c_cat.strip() or "kurtis",
                                supplier_price=float(c_price),
                                rating=float(c_rating),
                                review_count=int(c_reviews),
                                sizes=c_sizes.strip() or None,
                                meesho_url=c_url.strip() or None,
                                image_url=c_img.strip() or None,
                                source="manual",
                            ),
                        )
                    st.success(f"Added candidate #{created.id} ('{created.name}').")
                    st.rerun()

    act1, act2, act3, act4 = st.columns(4)
    if act1.button("Score New Candidates"):
        with SessionLocal() as db:
            scored = score_pending_candidates(db)
        st.success(f"Scored {len(scored)} candidate(s).")
        st.rerun()
    if act2.button("Send Daily Alerts (Dry-Run)"):
        with SessionLocal() as db:
            disp = send_daily_alerts(db, dry_run=True)
        st.info(
            f"Dry-run alerts: {disp.candidate_alerts_sent} candidate(s), "
            f"{disp.keyword_gap_alerts_sent} keyword gap(s), "
            f"{disp.skipped_due_to_cap} skipped by cap ({disp.daily_cap}/day)."
        )
        st.rerun()
    act3.download_button(
        "Export Shopify CSV",
        data=shopify_csv,
        file_name="amina-shopify-products.csv",
        mime="text/csv",
    )
    act4.download_button(
        "Export WooCommerce CSV",
        data=woo_csv,
        file_name="amina-woocommerce-products.csv",
        mime="text/csv",
    )

    if candidates:
        st.dataframe(
            [
                {
                    "id": c.id,
                    "status": c.status,
                    "name": c.name,
                    "category": c.category,
                    "supplier_inr": c.supplier_price_inr,
                    "rec_price_inr": c.recommended_price_inr,
                    "exp_profit_inr": c.expected_profit_inr,
                    "score": c.promotion_score,
                    "return_risk": c.return_risk_level,
                    "rating": c.rating,
                    "decision": c.decision,
                    "reason": c.score_reason,
                }
                for c in candidates
            ],
            use_container_width=True,
            hide_index=True,
        )
        for c in candidates[:10]:
            if c.status in ("scored", "alerted", "approved"):
                with st.container(border=True):
                    st.markdown(
                        f"**#{c.id} {c.name}** — `{c.status}` | Supplier ₹{c.supplier_price_inr:.0f} → "
                        f"Suggested ₹{(c.recommended_price_inr or 0):.0f} | "
                        f"Exp. Profit ₹{(c.expected_profit_inr or 0):.0f} | "
                        f"Score {c.promotion_score or 0:.1f}"
                    )
                    if c.score_reason:
                        st.caption(c.score_reason)
                    b1, b2, b3, b4 = st.columns(4)
                    if c.status in ("scored", "alerted"):
                        if b1.button("Approve → Draft", key=f"disc_app_{c.id}", type="primary"):
                            with SessionLocal() as db:
                                handle_candidate_decision(db, c.id, decision="approve", reason="dashboard")
                            st.rerun()
                        if b2.button("Reject", key=f"disc_rej_{c.id}"):
                            with SessionLocal() as db:
                                handle_candidate_decision(db, c.id, decision="reject", reason="dashboard")
                            st.rerun()
                        if b3.button("Snooze 3d", key=f"disc_snz_{c.id}"):
                            with SessionLocal() as db:
                                handle_candidate_decision(db, c.id, decision="snooze", reason="dashboard")
                            st.rerun()
                    if c.status == "approved":
                        if b4.button("Publish Live", key=f"disc_pub_{c.id}", type="primary"):
                            with SessionLocal() as db:
                                publish_draft_listing(db, c.id)
                            st.rerun()
    else:
        st.info("No candidates queued yet. Add one above, use the Chrome extension/bookmarklet, or upload a CSV.")

    st.divider()
    st.subheader("Feedback Learning Summary")
    st.caption(
        f"Decisions: {learning.total_decisions} "
        f"(Approved: {learning.approved_count}, Rejected: {learning.rejected_count}, Snoozed: {learning.snoozed_count}) | "
        f"Labeled orders: {learning.labeled_orders_count} "
        f"(Sales: {learning.sale_orders_count}, Returns/RTO: {learning.return_orders_count})"
    )
    if learning.by_category:
        st.dataframe(
            [row.model_dump() for row in learning.by_category],
            use_container_width=True,
            hide_index=True,
        )


def _render_decision_log(snapshot) -> None:
    st.subheader("AI Decision Log")
    modules = sorted({entry.module for entry in snapshot.decision_log})
    selected = st.selectbox("Filter by module", options=["all", *modules], index=0)
    rows = [
        entry.model_dump()
        for entry in snapshot.decision_log
        if selected == "all" or entry.module == selected
    ]
    if rows:
        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.info("No AI decisions logged yet.")


def main() -> None:
    """Render the Streamlit dropshipping control dashboard."""
    init_db()
    st.set_page_config(page_title="Amina", layout="wide")
    st.title("Amina — Storefront Dropshipping Dashboard")

    with st.sidebar:
        st.header("Controls")
        days = st.selectbox("Analytics Window (days)", options=[7, 14, 30, 90], index=2)
        st.caption(
            "Safety rule active: nothing spends ad budget or updates live storefront "
            "prices without your explicit approval."
        )

    with SessionLocal() as db:
        snapshot = get_dashboard_snapshot(db, days=int(days), decision_limit=150)

    tab_overview, tab_discovery, tab_funnel, tab_approvals, tab_agents, tab_log = st.tabs(
        [
            "Overview & Products",
            "Discovery & Keywords",
            "Funnel & Segments",
            f"Approvals & Alerts ({snapshot.approvals.total_pending})",
            "Orchestrator & Weekly Report",
            "AI Decision Log",
        ]
    )

    with tab_overview:
        _render_overview(snapshot)
    with tab_discovery:
        _render_discovery()
    with tab_funnel:
        _render_funnel_and_segments(snapshot)
    with tab_approvals:
        _render_approvals_and_alerts(snapshot)
    with tab_agents:
        _render_orchestrator_and_report()
    with tab_log:
        _render_decision_log(snapshot)


if __name__ == "__main__":
    main()
