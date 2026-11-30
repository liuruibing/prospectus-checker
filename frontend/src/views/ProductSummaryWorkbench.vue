<template>
  <div class="workbench-page">
    <app-topbar />
    <main class="workbench-main summary-workbench-main" v-loading="loading">
      <nav class="task-detail-nav summary-task-nav"><router-link :to="returnPath"><i class="el-icon-arrow-left" /> 核对任务</router-link><span class="detail-nav-divider" /><el-tag v-if="job" size="small" :type="job.status === 'failed' ? 'danger' : job.status === 'completed' ? '' : 'info'">{{ jobStatus }}</el-tag><div v-if="result" class="summary-detail-title"><strong :title="result.documents.product_summary.filename">{{ result.documents.product_summary.filename }}</strong><small>产品资料概要</small></div><span v-if="elapsed" class="detail-elapsed">执行用时 {{ elapsed }}</span></nav>
      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
      <div v-if="job && job.status !== 'completed'" class="task-execution-state" :class="{ failed: job.status === 'failed' }"><i :class="job.status === 'failed' ? 'el-icon-circle-close' : 'el-icon-loading'" /><strong>{{ job.message }}</strong><span v-if="job.error">{{ job.error }}</span></div>
      <div v-if="job && job.status !== 'completed' && job.steps" class="summary-progress"><span v-for="step in progressSteps" :key="step.key"><i :class="job.steps[step.key]" />{{ step.label }}<small>{{ stepLabel(job.steps[step.key]) }}</small></span></div>
      <div v-if="result && result.warnings && result.warnings.length" class="warning-box"><i class="el-icon-warning-outline" /><div><p v-for="(warning, index) in result.warnings" :key="index">{{ warning }}</p></div></div>
      <section v-if="result" class="summary-review-layout">
        <aside class="findings-panel">
          <div class="panel-heading"><h2>核对结果</h2><el-select v-model="statusFilter" size="mini" class="result-category-filter" aria-label="按核对结果筛选"><el-option label="全部结果" value="" /><el-option label="存在差异" value="difference" /><el-option label="待人工复核" value="review" /><el-option label="一致" value="match" /></el-select><el-tag size="small" :type="tagType(result.status)">{{ statusLabel(result.status) }}</el-tag></div>
          <div class="findings-subheading"><span class="difference-total">已比对 {{ result.compared_count || 0 }} 项，<span class="review-count">待复核 {{ (result.unresolved_count || 0) + (result.not_checked_count || 0) }} 项</span></span></div>
          <div class="summary-items">
            <section v-for="group in groupedItems" :key="group.id" class="module-card" :class="{ expanded: expandedGroupId === group.id }">
              <button type="button" class="module-toggle" :aria-expanded="expandedGroupId === group.id" @click="toggleGroup(group.id)">
                <span class="status-dot" :class="statusClass(groupStatus(group))" />
                <span class="module-title">{{ group.label }}</span>
                <span class="module-count">{{ groupStatus(group) === 'MATCH' ? '一致' : (group.items.length + group.historyItems.length) + ' 项' }}</span>
                <i :class="expandedGroupId === group.id ? 'el-icon-arrow-up' : 'el-icon-arrow-down'" />
              </button>
              <div v-if="expandedGroupId === group.id" class="module-details">
                <div v-for="entry in group.items" :key="entry.item.key" class="summary-item" :class="[{ selected: selectedIndex === entry.index }, statusClass(entry.item.status)]">
                  <button type="button" class="summary-item-main" @click="selectItem(entry.index)">
                    <span class="status-dot" :class="statusClass(entry.item.status)" />
                    <span class="summary-item-body"><strong>{{ entry.item.label }}</strong><span v-if="isSingleSideNote(entry.item)" class="note-excerpt">{{ noteSummaryText(entry.item) }}</span><span v-else>{{ valueText(entry.item.summary) }} <i class="el-icon-right" /> {{ valueText(entry.item.reference) }}</span><small>{{ referenceLabel(entry.item.reference) }}<template v-if="itemReason(entry.item)">{{ entry.item.reference && entry.item.reference.role ? "：" : "" }}{{ entry.item.short_reason || shortReason(itemReason(entry.item)) }}</template></small></span>
                    <el-tag size="mini" :type="tagType(entry.item.status)">{{ statusLabel(entry.item.status) }}</el-tag>
                  </button>
                  <details v-if="hasDetailedReason(itemReason(entry.item), entry.item.short_reason || shortReason(itemReason(entry.item)))" class="reason-details"><summary><i class="el-icon-caret-right reason-caret" /><span>查看完整依据</span></summary><p>{{ itemReason(entry.item) }}</p></details>
                  <div v-if="resultCategory(entry.item.status) === 'review'" class="summary-item-actions">
                    <button type="button" class="draft-exception-button" @click="draftException(entry.item)">草拟例外</button>
                  </div>
                </div>
                <div v-if="group.historyItems.length" class="history-perf-box">
                  <button type="button" class="history-perf-toggle" :aria-expanded="Boolean(expandedHistoryGroups[group.id])" @click="toggleHistoryGroup(group.id)">
                    <span class="status-dot unresolved" />
                    <span class="history-perf-title">
                      <strong>{{ historyPerfRangeLabel(group.historyItems) }}</strong>
                      <small>未上传上一期产品资料概要或对应年报</small>
                    </span>
                    <i :class="expandedHistoryGroups[group.id] ? 'el-icon-arrow-up' : 'el-icon-arrow-down'" />
                  </button>
                  <div v-if="expandedHistoryGroups[group.id]" class="history-perf-list">
                    <div v-for="entry in group.historyItems" :key="entry.item.key" class="summary-item" :class="[{ selected: selectedIndex === entry.index }, statusClass(entry.item.status)]">
                      <button type="button" class="summary-item-main" @click="selectItem(entry.index)">
                        <span class="status-dot" :class="statusClass(entry.item.status)" />
                        <span class="summary-item-body"><strong>{{ entry.item.label }}</strong><span>{{ valueText(entry.item.summary) }} <i class="el-icon-right" /> {{ valueText(entry.item.reference) }}</span><small>{{ entry.item.short_reason || shortReason(itemReason(entry.item)) }}</small></span>
                        <el-tag size="mini" :type="tagType(entry.item.status)">{{ statusLabel(entry.item.status) }}</el-tag>
                      </button>
                      <details v-if="hasDetailedReason(itemReason(entry.item), entry.item.short_reason || shortReason(itemReason(entry.item)))" class="reason-details"><summary><i class="el-icon-caret-right reason-caret" /><span>查看完整依据</span></summary><p>{{ itemReason(entry.item) }}</p></details>
                    </div>
                  </div>
                </div>
              </div>
            </section>
            <el-empty v-if="!groupedItems.length" description="暂无核对结果" />
          </div>
          <div class="legend-note"><span><i class="legend-dot mismatch" />披露差异</span><span><i class="legend-dot unresolved" />待复核</span></div>
        </aside>
        <section class="summary-document-panel">
          <div class="summary-document-heading"><span>产品资料概要</span><strong>{{ summaryDocument && summaryDocument.filename }}</strong></div>
          <pdf-viewer v-if="summaryDocument" ref="summaryViewer" role-name="product_summary" title="产品资料概要" :document-info="summaryDocument" :evidences="summaryEvidences" />
          <el-empty v-else description="概要文件不可用" />
        </section>
        <section v-if="currentItem && currentItem.reference && currentItem.reference.role === 'fee_api'" class="summary-document-panel">
          <div class="summary-document-heading">
            <span>{{ referenceLabel(currentItem.reference) }}</span>
            <strong :title="currentItem.reference.reference_id || ''">{{ currentItem.reference.reference_id || '实时接口校验' }}</strong>
            <el-tag size="mini" class="fee-source-tag" :type="currentItem.reference.source === 'mock' ? 'warning' : 'success'">
              {{ currentItem.reference.source === 'mock' ? '模拟数据' : '实时接口' }}
            </el-tag>
          </div>
          <div class="fee-api-pane">
            <div class="fee-api-toolbar">
              <span class="fee-api-badge">接</span>
              <div class="fee-api-toolbar-title">
                <strong>{{ currentItem.label }}</strong>
                <small>{{ feeSourceLabel(currentItem.reference) }}<template v-if="currentItem.reference.query && currentItem.reference.query.fund_code"> · 基金 {{ currentItem.reference.query.fund_code }}</template></small>
              </div>
              <el-tag size="small" :type="tagType(currentItem.status)">{{ statusLabel(currentItem.status) }}</el-tag>
            </div>
            <div class="fee-api-body">
              <div class="fee-card fee-compare-card">
                <div class="fee-compare-grid">
                  <div class="fee-value-box">
                    <span class="fee-box-label">产品资料概要披露值</span>
                    <strong class="fee-box-value">{{ valueText(currentItem.summary) }}</strong>
                  </div>
                  <div class="fee-compare-arrow"><i class="el-icon-right" /></div>
                  <div class="fee-value-box is-reference">
                    <span class="fee-box-label">费用接口参考值</span>
                    <strong class="fee-box-value">{{ valueText(currentItem.reference) }}</strong>
                  </div>
                </div>
                <div class="fee-conclusion" :class="statusClass(currentItem.status)">
                  <span class="status-dot" :class="statusClass(currentItem.status)" />
                  <div class="fee-conclusion-text">
                    <p>{{ currentItem.short_reason || shortReason(currentItem.reason) || statusLabel(currentItem.status) }}</p>
                    <details v-if="hasDetailedReason(currentItem.reason, currentItem.short_reason || shortReason(currentItem.reason))" class="fee-reason-details">
                      <summary><i class="el-icon-caret-right reason-caret" /><span>查看完整依据</span></summary>
                      <p>{{ currentItem.reason }}</p>
                    </details>
                  </div>
                </div>
              </div>

              <div class="fee-card">
                <div class="fee-card-header">
                  <strong>接口核验参数与返回</strong>
                  <span v-if="currentItem.reference.reference_id" class="fee-card-sub">流水 {{ currentItem.reference.reference_id }}</span>
                </div>
                <div class="fee-meta-grid">
                  <div class="fee-meta-cell">
                    <span>基金代码</span>
                    <strong>{{ currentItem.reference.query && currentItem.reference.query.fund_code || '—' }}</strong>
                  </div>
                  <div class="fee-meta-cell">
                    <span>份额类别</span>
                    <strong>{{ feeShareLabel(currentItem.reference.query) }}</strong>
                  </div>
                  <div class="fee-meta-cell">
                    <span>查询基准日</span>
                    <strong>{{ currentItem.reference.query && currentItem.reference.query.as_of_date || '—' }}</strong>
                  </div>
                  <div class="fee-meta-cell">
                    <span>费用科目</span>
                    <strong>{{ currentItem.reference.data && currentItem.reference.data.category || currentItem.label }}</strong>
                  </div>
                  <div class="fee-meta-cell">
                    <span>数据来源</span>
                    <strong>{{ feeSourceLabel(currentItem.reference) }}</strong>
                  </div>
                  <div class="fee-meta-cell">
                    <span>参考批次号</span>
                    <strong>{{ currentItem.reference.reference_id || '—' }}</strong>
                  </div>
                  <div v-if="feeAmountTypeLabel(currentItem.reference.data)" class="fee-meta-cell">
                    <span>费用口径</span>
                    <strong>{{ feeAmountTypeLabel(currentItem.reference.data) }}</strong>
                  </div>
                  <div v-if="currentItem.reference.data && currentItem.reference.data.period" class="fee-meta-cell">
                    <span>统计年度</span>
                    <strong>{{ currentItem.reference.data.period }}</strong>
                  </div>
                </div>
              </div>

              <div v-if="feeApiEntries.length" class="fee-card">
                <div class="fee-card-header">
                  <strong>本任务费用接口核对汇总</strong>
                  <span class="fee-card-sub">点击行可切换核对项</span>
                </div>
                <div class="fee-summary-list">
                  <button
                    v-for="entry in feeApiEntries"
                    :key="entry.item.key"
                    type="button"
                    class="fee-summary-row"
                    :class="{ active: selectedIndex === entry.index }"
                    @click="selectItem(entry.index)"
                  >
                    <span class="status-dot" :class="statusClass(entry.item.status)" />
                    <span class="fee-row-label">{{ entry.item.label }}</span>
                    <span class="fee-row-vals">{{ valueText(entry.item.summary) }} <i class="el-icon-right" /> {{ valueText(entry.item.reference) }}</span>
                    <el-tag size="mini" :type="tagType(entry.item.status)">{{ statusLabel(entry.item.status) }}</el-tag>
                  </button>
                </div>
              </div>
            </div>
            <div class="fee-api-footer">
              <span>核验方式：费用接口直连比对</span>
              <span>共 {{ feeApiEntries.length }} 项费用接口核对</span>
            </div>
          </div>
        </section>
        <section v-else class="summary-document-panel">
          <div v-if="referenceDocument" class="summary-document-heading">
            <div v-if="referenceRoles.length > 1" class="summary-reference-tabs" role="tablist" aria-label="参考文档">
              <button
                v-for="role in referenceRoles"
                :key="role.key"
                type="button"
                role="tab"
                :aria-selected="activeRole === role.key"
                :class="{ active: activeRole === role.key }"
                @click="activeRole = role.key"
              >{{ role.label }}</button>
            </div>
            <span v-else>{{ roleLabel(activeRole) }}</span>
            <strong :title="referenceDocument.filename">{{ referenceDocument.filename }}</strong>
          </div>
          <pdf-viewer v-if="referenceDocument" ref="referenceViewer" :role-name="activeRole" :title="roleLabel(activeRole)" :document-info="referenceDocument" :evidences="referenceEvidences" />
          <el-empty v-else description="参考文件不可用" />
        </section>
      </section>
    </main>
  </div>
</template>

<script>
import axios from "axios";
import { shortReason } from "../reason-text";
import AppTopbar from "../components/AppTopbar.vue";
import PdfViewer from "../components/PdfViewer.vue";
export default {
  name: "ProductSummaryWorkbench",
  components: { AppTopbar, PdfViewer },
  props: { taskId: { type: String, required: true } },
  data() { return { job: null, result: null, loading: true, error: "", selectedIndex: 0, statusFilter: "", expandedGroupId: "", expandedHistoryGroups: {}, activeRole: "", now: Date.now(), timer: null, pollTimer: null }; },
  computed: {
    progressSteps() { return [{ key: "preflight", label: "文件检查" }, { key: "source_index", label: "文档解析" }, { key: "primary_lookup", label: "指标定位" }, { key: "fallback_lookup", label: "补充校验" }, { key: "comparison", label: "结果核对" }]; },
    returnPath() { return this.$route.query.returnTo || "/"; },
    availableRoles() {
      const documents = this.result && this.result.documents || {};
      const roles = [{ key: "product_summary", label: "产品资料概要" }, { key: "periodic_report", label: "定期报告" }, { key: "previous_product_summary", label: "上一期产品资料概要" }, { key: "prospectus", label: "招募说明书" }];
      Object.keys(documents).filter((key) => /^summary_report_\d+$/.test(key)).forEach((key) => {
        roles.push({ key, label: documents[key].filename || "补充定期报告" });
      });
      return roles.filter((role) => documents[role.key]);
    },
    referenceRoles() { return this.availableRoles.filter((role) => role.key !== "product_summary"); },
    displayItems() { return this.result ? this.result.items.filter((item) => !["SKIPPED", "NO_COMMON_CONTENT", "NOT_APPLICABLE"].includes(item.status)) : []; },
    filteredItems() { return this.displayItems.filter((item) => !this.statusFilter || this.resultCategory(item.status) === this.statusFilter); },
    groupedItems() {
      const labels = { fund_profile: "基金基本信息", investment_details: "投资信息", fees: "费用信息" };
      const groupOrder = ["基金基本信息", "投资信息", "费用信息"];
      const itemOrder = [
        "基金简称", "基金代码", "基金管理人", "基金托管人", "基金合同生效日",
        "基金经理", "开始担任本基金经理的日期", "场内简称与扩位证券简称",
        "投资目标", "主要投资策略", "业绩比较基准", "风险收益特征",
        "管理费率", "托管费率", "审计费用", "信息披露费",
      ];
      const groups = new Map();
      this.filteredItems.forEach((item, index) => {
        const rawId = item.module_id || "other";
        const label = labels[rawId] || rawId || "其他信息";
        if (!groups.has(label)) groups.set(label, { id: label, label, items: [] });
        groups.get(label).items.push({ item, index });
      });
      const rank = (list, value) => {
        const idx = list.indexOf(value);
        return idx >= 0 ? idx : list.length;
      };
      return Array.from(groups.values())
        .sort((a, b) => rank(groupOrder, a.label) - rank(groupOrder, b.label))
        .map((group) => {
          const sorted = group.items.slice().sort((a, b) => {
            const diff = rank(itemOrder, a.item.label) - rank(itemOrder, b.item.label);
            return diff !== 0 ? diff : a.index - b.index;
          });
          const history = sorted.filter((entry) => this.isUnverifiedHistoryPerf(entry.item));
          const collapseHistory = history.length >= 2;
          return {
            ...group,
            items: collapseHistory ? sorted.filter((entry) => !this.isUnverifiedHistoryPerf(entry.item)) : sorted,
            historyItems: collapseHistory ? history : [],
          };
        });
    },
    currentItem() { return this.filteredItems[this.selectedIndex]; },
    feeApiEntries() {
      return this.filteredItems
        .map((item, index) => ({ item, index }))
        .filter((entry) => entry.item.reference && entry.item.reference.role === "fee_api");
    },
    summaryDocument() { return this.result && this.result.documents.product_summary || null; },
    referenceDocument() { return this.result && this.result.documents[this.activeRole] || null; },
    summaryEvidences() { return this.toViewerEvidences(this.currentItem && this.currentItem.summary); },
    referenceEvidences() { const item = this.currentItem; return this.toViewerEvidences(item && item.references && item.references[this.activeRole]); },
    elapsed() {
      if (!this.job || !this.job.started_at) return "";
      const start = Date.parse(this.job.started_at), end = this.job.completed_at ? Date.parse(this.job.completed_at) : this.now;
      if (!Number.isFinite(start) || !Number.isFinite(end)) return "";
      const seconds = Math.max(0, Math.floor((end - start) / 1000));
      return String(Math.floor(seconds / 60)).padStart(2, "0") + ":" + String(seconds % 60).padStart(2, "0");
    },
    jobStatus() { return this.job && this.job.status === "completed" ? "已完成" : this.job && this.job.status === "failed" ? "失败" : "核对中"; },
  },
  watch: {
    taskId: { immediate: true, handler() { this.statusFilter = ""; this.selectedIndex = 0; this.expandedGroupId = ""; this.expandedHistoryGroups = {}; this.load(); } },
    statusFilter() {
      const firstGroup = this.groupedItems[0];
      const firstEntry = firstGroup && (firstGroup.items[0] || firstGroup.historyItems[0]);
      this.expandedGroupId = firstGroup ? firstGroup.id : "";
      this.selectedIndex = firstEntry ? firstEntry.index : 0;
      this.activeRole = this.preferredRoleForItem(this.currentItem);
    },
    groupedItems(groups) {
      if (!groups.length) {
        this.expandedGroupId = "";
        return;
      }
      if (!groups.some((group) => group.id === this.expandedGroupId)) {
        this.expandedGroupId = groups[0].id;
        const firstEntry = groups[0].items[0] || groups[0].historyItems[0];
        if (firstEntry && !this.filteredItems[this.selectedIndex]) {
          this.selectedIndex = firstEntry.index;
        }
      }
    },
    activeRole() { this.$nextTick(() => this.scrollEvidence()); },
    selectedIndex() { this.$nextTick(() => this.scrollEvidence()); },
  },
  mounted() { this.timer = window.setInterval(() => { this.now = Date.now(); }, 1000); this.pollTimer = window.setInterval(() => { if (this.job && ["queued", "running"].includes(this.job.status)) this.load(true); }, 3000); },
  beforeDestroy() { window.clearInterval(this.timer); window.clearInterval(this.pollTimer); },
  methods: {
    shortReason,
    hasDetailedReason(fullReason, conciseReason) {
      const clean = (value) => String(value || "").trim().replace(/[。.；;]+$/, "");
      const full = clean(fullReason);
      const concise = clean(conciseReason);
      if (!full || full === concise) return false;
      return full.length > concise.length + 6;
    },
    itemReason(item) {
      const reference = item.reference || {};
      if (item.status === "NOT_CHECKED" && item.primary_lookup && item.primary_lookup.status === "NOT_APPLICABLE") {
        const reportName = this.result && this.result.documents.periodic_report && this.result.documents.periodic_report.filename || "";
        if (["audit_fee", "disclosure_fee"].includes(item.key) && /季度报告/.test(reportName)) {
          return "当前上传的是季度报告，报告类型不适用于年度预估费用核对；请使用中期报告或年度报告。";
        }
        return "当前定期报告类型不适用于此项核对，请使用适用的报告。";
      }
      if (item.status === "MATCH" && reference.role === "prospectus") {
        return item.fallback_lookup && item.fallback_lookup.comparison_reason || "概要与补充招募说明书的本项披露一致。";
      }
      if (item.status === "MATCH") return reference.reason || item.reason || "双方字段原文及引用已通过核验，核对一致。";
      if (
        reference.role !== "prospectus"
        && item.fallback_lookup
        && item.fallback_lookup.status === "UNRESOLVED"
        && item.fallback_lookup.reason
        && item.reason
        && item.reason !== item.fallback_lookup.reason
        && item.reason.indexOf("招募说明书") === -1
      ) {
        return item.reason + "（补充招募说明书：" + item.fallback_lookup.reason + "）";
      }
      return item.reason;
    },
    groupStatus(group) {
      const statuses = [...group.items, ...(group.historyItems || [])].map((entry) => entry.item.status);
      if (statuses.every((status) => status === "MATCH")) return "MATCH";
      if (statuses.includes("MISMATCH")) return "MISMATCH";
      if (statuses.some((status) => ["UNRESOLVED", "UNRESOLVED_STRUCTURE", "UNRESOLVED_ROW_IDENTITY"].includes(status))) return "UNRESOLVED";
      return statuses[0] || "NOT_CHECKED";
    },
    isUnverifiedHistoryPerf(item) {
      return Boolean(
        item
        && item.status === "UNRESOLVED"
        && String(item.key || "").startsWith("annual_nav_performance_chart_")
        && item.summary && item.summary.raw_text
        && !(item.reference && item.reference.raw_text),
      );
    },
    historyPerfRangeLabel(entries) {
      const years = entries
        .map((entry) => {
          const match = String(entry.item.key || entry.item.label || "").match(/(20\d{2})/);
          return match ? Number(match[1]) : null;
        })
        .filter((year) => year !== null);
      if (years.length >= 2) {
        return `${Math.min(...years)}–${Math.max(...years)} 年历年业绩暂未核验（共 ${entries.length} 项）`;
      }
      return `历史年度业绩暂未核验（共 ${entries.length} 项）`;
    },
    toggleHistoryGroup(groupId) {
      this.$set(this.expandedHistoryGroups, groupId, !this.expandedHistoryGroups[groupId]);
    },
    toggleGroup(groupId) { this.expandedGroupId = this.expandedGroupId === groupId ? "" : groupId; },
    resultCategory(status) {
      if (status === "MATCH") return "match";
      if (["MISMATCH", "MISSING_ROW", "MISSING_FIELD", "MISSING_MODULE", "RANK_ORDER_CHANGED"].includes(status)) return "difference";
      if (["UNRESOLVED", "NOT_CHECKED", "UNRESOLVED_STRUCTURE", "UNRESOLVED_ROW_IDENTITY"].includes(status)) return "review";
      return "not-compared";
    },
    async load(silent) {
      if (!silent) this.loading = true;
      try {
        const { data } = await axios.get("/api/jobs/" + encodeURIComponent(this.taskId));
        this.job = data; this.result = data.result || null; this.error = "";
        const firstGroup = this.groupedItems[0];
        const firstEntry = firstGroup && (firstGroup.items[0] || firstGroup.historyItems[0]);
        if (!silent && firstEntry) {
          this.expandedGroupId = firstGroup.id;
          this.selectedIndex = firstEntry.index;
        }
        if (this.result && (!silent || !this.activeRole || !this.result.documents[this.activeRole])) {
          this.activeRole = this.preferredRoleForItem(this.currentItem);
        }
      } catch (error) { this.error = error.response && error.response.data && error.response.data.detail || "无法读取核对任务"; }
      finally { this.loading = false; }
    },
    preferredRoleForItem(item) {
      if (!item) return this.referenceRoles[0] && this.referenceRoles[0].key || "";
      const preferredKeys = [
        item.selected_reference && item.selected_reference.role,
        item.reference && item.reference.role,
        ...this.referenceRoles.map((role) => role.key),
      ].filter(Boolean);
      const withEvidence = preferredKeys.find((key) => {
        const ref = item.references && item.references[key];
        return ref && Array.isArray(ref.evidence) && ref.evidence.length > 0 && this.result && this.result.documents[key];
      });
      if (withEvidence) return withEvidence;
      const validPreferred = preferredKeys.find((key) => this.result && this.result.documents[key]);
      return validPreferred || (this.referenceRoles[0] && this.referenceRoles[0].key) || "";
    },
    selectItem(index) { this.selectedIndex = index; this.activeRole = this.preferredRoleForItem(this.filteredItems[index]); },
    draftException(item) { this.$message.info("已选择「" + (item && item.label || "该待复核项") + "」草拟例外"); },
    toViewerEvidences(side) { const item = this.currentItem; return (side && side.evidence || []).map((source) => ({ ...source, status: "LOCATED", field_label: item.label, difference_status: item.status })); },
    scrollEvidence() { const summary = this.summaryEvidences[0], reference = this.referenceEvidences[0]; if (summary && this.$refs.summaryViewer) this.$refs.summaryViewer.scrollToPage(summary.page); if (reference && this.$refs.referenceViewer) this.$refs.referenceViewer.scrollToPage(reference.page); },
    roleLabel(role) { const item = this.availableRoles.find((value) => value.key === role); return item ? item.label : ({ fee_api: "费用接口", eligible_quarter: "适用季报" })[role] || ""; },
    referenceLabel(reference) {
      return reference && reference.source === "mock" ? "费用接口模拟数据" : this.roleLabel(reference && reference.role);
    },
    feeShareLabel(query) { return query && query.share_class ? query.share_class + " 类" : "全部 / 未分级"; },
    feeAmountTypeLabel(data) {
      const t = data && data.amount_type;
      return ({ annual_estimate: "年度预估", actual: "实际发生" })[t] || "";
    },
    feeSourceLabel(reference) { return reference && reference.source === "mock" ? "模拟数据（Mock）" : "费用参考 API"; },
    valueText(side) { return side && side.raw_text || "—"; },
    isSingleSideNote(item) { return Boolean(item && /_note$/.test(item.key || "") && !(item.reference && item.reference.role)); },
    noteSummaryText(item) {
      const raw = item && item.summary && item.summary.raw_text || "";
      if (!raw) return "未定位到相关备注原文";
      const lines = raw.split(/\r?\n/).map((line) => line.trim()).filter((line) => {
        if (!line || /^#/.test(line) || /^\|/.test(line) || /^单位[:：]\s*[%％元万元]+$/.test(line)) return false;
        if (/^(?:以下费用将从基金资产中扣除|注?[:：]?\s*基金名称)/.test(line)) return false;
        return true;
      });
      const seen = new Set();
      const deduped = [];
      lines.forEach((line) => {
        const key = line.replace(/[\s,，。：:]/g, "");
        if (key && !seen.has(key)) {
          seen.add(key);
          deduped.push(line);
        }
      });
      return (deduped.length ? deduped.join(" ") : raw).trim();
    },
    statusClass(status) { return String(status || "").toLowerCase().replace(/_/g, "-"); },
    statusLabel(status) { return ({ MATCH: "一致", MISMATCH: "存在差异", UNRESOLVED: "待复核", NO_COMMON_CONTENT: "无可比较内容", NOT_CHECKED: "待复核", SOURCE_MISSING: "缺少来源", SKIPPED: "待复核" })[status] || "待复核"; },
    stepLabel(status) { return ({ queued: "等待", running: "处理中", completed: "完成", failed: "失败" })[status] || "等待"; },
    tagType(status) { return status === "MATCH" ? "" : status === "MISMATCH" ? "danger" : ["SKIPPED", "NO_COMMON_CONTENT"].includes(status) ? "info" : "warning"; },
  },
};
</script>

<style scoped>
.fee-source-tag { margin-left: auto; flex: 0 0 auto; }
.fee-api-pane {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border: .5px solid var(--slate-6);
  border-radius: 0 0 6px 6px;
  background: #fff;
  overflow: hidden;
}
.fee-api-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 48px;
  padding: 8px 14px;
  background: var(--slate-1);
  border-bottom: .5px solid var(--slate-5);
}
.fee-api-badge {
  width: 28px;
  height: 28px;
  flex: 0 0 28px;
  display: grid;
  place-items: center;
  border-radius: 5px;
  background: var(--blue-9);
  color: #fff;
  font-size: 13px;
  font-weight: 700;
}
.fee-api-toolbar-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.fee-api-toolbar-title strong {
  color: var(--slate-12);
  font-size: 13.5px;
  font-weight: 600;
}
.fee-api-toolbar-title small {
  color: var(--slate-11);
  font-size: 11.5px;
}
.fee-api-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px;
  background: var(--slate-2);
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.fee-card {
  background: #fff;
  border: .5px solid var(--slate-5);
  border-radius: 6px;
  padding: 14px 16px;
}
.fee-compare-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: 12px;
}
.fee-value-box {
  padding: 12px 14px;
  border-radius: 6px;
  background: var(--slate-1);
  border: .5px solid var(--slate-5);
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.fee-value-box.is-reference {
  background: var(--blue-3);
  border-color: var(--blue-6);
}
.fee-box-label {
  color: var(--slate-11);
  font-size: 11.5px;
}
.fee-box-value {
  color: var(--slate-12);
  font-size: 20px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1.3;
  word-break: break-word;
}
.fee-value-box.is-reference .fee-box-value {
  color: var(--blue-11);
}
.fee-compare-arrow {
  color: var(--slate-9);
  font-size: 16px;
}
.fee-conclusion {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 5px;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  background: var(--slate-2);
  border: .5px solid var(--slate-5);
}
.fee-conclusion .status-dot { margin-top: 5px; }
.fee-conclusion.match {
  background: var(--green-3);
  border-color: #b4dfc4;
}
.fee-conclusion.mismatch {
  background: var(--red-3);
  border-color: #f3aeaf;
}
.fee-conclusion.unresolved {
  background: var(--amber-3);
  border-color: #eedc82;
}
.fee-conclusion-text {
  flex: 1;
  min-width: 0;
}
.fee-conclusion-text > p {
  margin: 0;
  color: var(--slate-12);
  font-size: 12.5px;
  line-height: 1.5;
}
.fee-reason-details {
  margin-top: 6px;
  font-size: 12px;
  color: var(--slate-11);
}
.fee-reason-details summary {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  list-style: none;
  cursor: pointer;
  color: var(--blue-11);
}
.fee-reason-details summary::-webkit-details-marker {
  display: none;
}
.fee-reason-details[open] .reason-caret {
  transform: rotate(90deg);
}
.fee-reason-details p {
  margin: 4px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.fee-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}
.fee-card-header strong {
  color: var(--slate-12);
  font-size: 13px;
  font-weight: 600;
}
.fee-card-sub {
  color: var(--slate-9);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}
.fee-meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 16px;
}
.fee-meta-cell {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border-radius: 4px;
  background: var(--slate-1);
  border: .5px solid var(--slate-4);
}
.fee-meta-cell span {
  color: var(--slate-11);
  font-size: 12px;
  flex-shrink: 0;
}
.fee-meta-cell strong {
  color: var(--slate-12);
  font-size: 12.5px;
  font-weight: 500;
  text-align: right;
  font-variant-numeric: tabular-nums;
  word-break: break-all;
}
.fee-summary-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.fee-summary-row {
  width: 100%;
  display: grid;
  grid-template-columns: 8px minmax(0, 1.2fr) minmax(0, 1.3fr) auto;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 5px;
  border: .5px solid var(--slate-5);
  background: #fff;
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color .15s ease-out, background-color .15s ease-out;
}
.fee-summary-row:hover {
  border-color: var(--blue-8);
  background: var(--slate-1);
}
.fee-summary-row.active {
  border-color: var(--blue-8);
  background: var(--blue-3);
}
.fee-row-label {
  color: var(--slate-12);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.fee-row-vals {
  color: var(--slate-11);
  font-variant-numeric: tabular-nums;
  font-size: 12.5px;
  white-space: nowrap;
}
.fee-api-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 36px;
  padding: 0 14px;
  border-top: .5px solid var(--slate-5);
  background: var(--slate-1);
  color: var(--slate-11);
  font-size: 12px;
}
</style>

<style>
.reason-details { margin-top: 4px; padding: 0 0 0 16px; font-size: 12px; color: var(--slate-11); }
.reason-details summary { display: inline-flex; align-items: center; gap: 3px; list-style: none; cursor: pointer; color: var(--blue-11); }
.reason-details summary::-webkit-details-marker { display: none; }
.reason-caret { font-size: 11px; transition: transform .15s ease-out; }
.reason-details[open] .reason-caret { transform: rotate(90deg); }
.reason-details p { margin: 4px 0 0; line-height: 1.45; white-space: pre-wrap; overflow-wrap: anywhere; }
.note-excerpt { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.history-perf-box {
  margin-top: 6px;
  border: .5px dashed var(--slate-6);
  border-radius: 6px;
  background: var(--slate-1);
}
.history-perf-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}
.history-perf-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.history-perf-title strong { font-size: 12.5px; color: var(--slate-12); font-weight: 500; }
.history-perf-title small { font-size: 11.5px; color: var(--slate-10); }
.history-perf-list {
  padding: 0 6px 6px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
</style>
