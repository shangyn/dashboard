<template>
  <div class="tyc-page">
    <!-- Top Control Bar -->
    <div class="tyc-topbar">
      <div class="tyc-topbar-left">
        <h2 class="tyc-title">{{ title }}</h2>
        <div class="tyc-segmented">
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'dashboard' }"
            @click="view = 'dashboard'"
          >
            📈 增长看板
          </button>
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'table' }"
            @click="view = 'table'"
          >
            📋 两年对比
          </button>
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'completion' }"
            @click="view = 'completion'"
          >
            📊 年度完成比
          </button>
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'dashboard_p' }"
            @click="view = 'dashboard_p'"
          >
            📈 增长看板（含配件）
          </button>
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'table_p' }"
            @click="view = 'table_p'"
          >
            📋 两年对比（含配件）
          </button>
          <button
            class="tyc-seg-btn"
            :class="{ active: view === 'completion_p' }"
            @click="view = 'completion_p'"
          >
            📊 年度完成比（含配件）
          </button>
        </div>
      </div>
      <div class="tyc-topbar-right">
        <span class="tyc-date">{{ datePrev }} ~ {{ dateCurr }}</span>
        <el-select
          v-model="selectedRegion"
          size="small"
          style="width:120px"
          clearable
          placeholder="全部大区"
        >
          <el-option v-for="r in regions" :key="r" :label="r" :value="r" />
          <el-option label="按大区" value="__region_only__" />
        </el-select>
        <el-button
          v-if="isPersonal"
          size="small"
          type="primary"
          plain
          @click="exportDetail"
        >
          导出含配件明细
        </el-button>
        <el-button size="small" type="primary" @click="exportExcel">导出Excel</el-button>
      </div>
    </div>

    <!-- Content Area -->
    <div class="tyc-content">
      <!-- Dashboard View -->
      <div v-show="isDashboard">
        <TwoYearDashboard
          :rows="isPersonal ? allRowsP : allRows"
          :regionOrder="regionOrder"
          :loading="loading"
          :selectedRegion="normalizedRegion"
        />
      </div>

      <!-- Table View -->
      <div v-show="isTable">
        <TwoYearTable
          ref="tableRef"
          :rows="isPersonal ? filteredRowsP : filteredRows"
          :metricGroups="metricGroups"
          :yearPrev="yearPrev"
          :yearCurr="yearCurr"
          :loading="loading"
        />
      </div>

      <!-- Annual Completion View -->
      <div v-show="isCompletion">
        <AnnualCompletionTable
          ref="completionRef"
          :rows="isPersonal ? completionFilteredRowsP : completionFilteredRows"
          :loading="completionLoading"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { getTwoYearComparison, getAnnualCompletion } from '../api/contract-completion'
import TwoYearTable from '../components/ContractCompletion/TwoYearTable.vue'
import TwoYearDashboard from '../components/ContractCompletion/TwoYearDashboard.vue'
import AnnualCompletionTable from '../components/ContractCompletion/AnnualCompletionTable.vue'

const loading = ref(false)
const view = ref('dashboard')
const selectedRegion = ref(null)
const tableRef = ref(null)
const completionRef = ref(null)

const title = ref('')
const datePrev = ref('')
const dateCurr = ref('')
const currentYear = new Date().getFullYear()
const yearPrev = ref(currentYear - 1)
const yearCurr = ref(currentYear)
const metricGroups = ref([])
const allRows = ref([])
const allRowsP = ref([])
const regions = ref([])
const regionOrder = ref([])

const isPersonal = computed(() => view.value === 'dashboard_p' || view.value === 'table_p' || view.value === 'completion_p')
const isDashboard = computed(() => view.value === 'dashboard' || view.value === 'dashboard_p')
const isTable = computed(() => view.value === 'table' || view.value === 'table_p')
const isCompletion = computed(() => view.value === 'completion' || view.value === 'completion_p')

function _filter(rows) {
  if (!selectedRegion.value) return rows
  if (selectedRegion.value === '__region_only__')
    return rows.filter(r => r.type === 'subtotal' || r.type === 'grand_total')
  return rows.filter(r =>
    r.region === selectedRegion.value || r.type === 'grand_total'
  )
}

const filteredRows = computed(() => _filter(allRows.value))
const filteredRowsP = computed(() => _filter(allRowsP.value))

const normalizedRegion = computed(() => {
  if (!selectedRegion.value || selectedRegion.value === '__region_only__') return null
  return selectedRegion.value
})

// ── Annual Completion ──
const completionLoading = ref(false)
const completionAllRows = ref([])
const completionAllRowsP = ref([])
const completionTitle = ref('')
const completionYear = ref(currentYear)

const completionFilteredRows = computed(() => _filter(completionAllRows.value))
const completionFilteredRowsP = computed(() => _filter(completionAllRowsP.value))

async function loadCompletion(personal) {
  completionLoading.value = true
  try {
    const res = await getAnnualCompletion(personal)
    const d = res.data
    completionTitle.value = d.title
    completionYear.value = d.year || currentYear
    if (personal) {
      completionAllRowsP.value = d.rows || []
    } else {
      completionAllRows.value = d.rows || []
    }
  } catch (e) {
    ElMessage.error('年度完成比数据加载失败')
  } finally {
    completionLoading.value = false
  }
}

async function loadTwoYearPersonal() {
  loading.value = true
  try {
    const res = await getTwoYearComparison(true)
    allRowsP.value = res.data.rows || []
  } catch (e) {
    ElMessage.error('数据加载失败')
  } finally {
    loading.value = false
  }
}

// 切换到含个人/年度完成比视图时懒加载
watch(view, (v) => {
  if ((v === 'dashboard_p' || v === 'table_p') && !allRowsP.value.length) {
    loadTwoYearPersonal()
  }
  if (v === 'completion' && !completionAllRows.value.length) {
    loadCompletion(false)
  }
  if (v === 'completion_p' && !completionAllRowsP.value.length) {
    loadCompletion(true)
  }
})

onMounted(() => fetchData())

async function fetchData() {
  loading.value = true
  try {
    const res = await getTwoYearComparison()
    const d = res.data
    title.value = d.title
    datePrev.value = d.date_prev_end
    dateCurr.value = d.date_curr_end
    yearPrev.value = d.year_prev
    yearCurr.value = d.year_curr
    metricGroups.value = d.metric_groups || []
    allRows.value = d.rows || []
    regions.value = d.region_order || []
    regionOrder.value = d.region_order || []
  } catch (e) {
    ElMessage.error('数据加载失败')
  } finally {
    loading.value = false
  }
}

function downloadFile(url, filename) {
  const token = localStorage.getItem('token')

  // IE11: fetch() 不可用，使用 XMLHttpRequest + msSaveOrOpenBlob
  if (window.navigator.msSaveOrOpenBlob) {
    const xhr = new XMLHttpRequest()
    xhr.open('GET', url, true)
    xhr.responseType = 'blob'
    xhr.setRequestHeader('Authorization', `Bearer ${token}`)
    xhr.onload = function () {
      if (xhr.status === 200) {
        window.navigator.msSaveOrOpenBlob(xhr.response, filename)
      } else {
        ElMessage.error('导出失败')
      }
    }
    xhr.onerror = function () { ElMessage.error('导出失败') }
    xhr.send()
    return
  }

  // 现代浏览器：fetch + Blob 下载
  fetch(url, { headers: { Authorization: `Bearer ${token}` } })
    .then(res => {
      if (!res.ok) throw new Error('Export failed')
      return res.blob()
    })
    .then(blob => {
      const a = document.createElement('a')
      a.href = URL.createObjectURL(blob)
      a.download = filename
      a.click()
      URL.revokeObjectURL(a.href)
    })
    .catch(() => ElMessage.error('导出失败'))
}

function exportExcel() {
  let url = isCompletion.value
    ? '/api/contract-completion/annual-completion/export'
    : '/api/contract-completion/two-year-comparison/export'

  const params = []
  if (isPersonal.value) params.push('include_personal=1')

  if (isCompletion.value && completionRef.value && !completionRef.value.showExtra) {
    params.push('hide_extra=1')
  }

  if (!isCompletion.value && tableRef.value && tableRef.value.hiddenKeys) {
    const hidden = [...tableRef.value.hiddenKeys]
    hidden.forEach(k => params.push('hidden=' + encodeURIComponent(k)))
  }

  if (params.length) url += '?' + params.join('&')

  const filename = isCompletion.value ? `${completionYear.value}年合同完成情况表.xlsx` : '两年对比表.xlsx'
  downloadFile(url, filename)
}

function exportDetail() {
  downloadFile(
    '/api/contract-completion/two-year-comparison/export-detail',
    '含配件模块金额拆分明细.xlsx',
  )
}
</script>

<style scoped>
.tyc-page { background: #f0f2f5; }

/* ── Top Control Bar ── */
.tyc-topbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  height: 52px;
  padding: 0 20px;
  background: #fff;
  border-bottom: 1px solid #e8eaed;
}
.tyc-topbar-left {
  display: flex;
  align-items: center;
  gap: 20px;
}
.tyc-title {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  color: #1a1a2e;
  white-space: nowrap;
}

/* ── Segmented Control ── */
.tyc-segmented {
  display: flex;
  background: #f1f5f9;
  border-radius: 8px;
  padding: 3px;
}
.tyc-seg-btn {
  padding: 5px 16px;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 600;
  outline: none;
  color: #888;
  background: transparent;
  border: none;
  cursor: pointer;
  transition: all .2s;
  white-space: nowrap;
}
.tyc-seg-btn.active {
  background: #fff;
  color: #1a73e8;
  font-weight: 700;
  box-shadow: 0 1px 3px rgba(0,0,0,.1);
}
.tyc-seg-btn:hover:not(.active) { color: #555; }

/* ── Topbar Right ── */
.tyc-topbar-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}
.tyc-date { font-size: 11px; color: #999; white-space: nowrap; }

/* ── Content ── */
.tyc-content {
  padding: 14px 20px;
  min-width: 0;
}

/* ── Responsive ── */
@media (max-width: 900px) {
  .tyc-topbar {
    flex-wrap: wrap;
    height: auto;
    padding: 8px 12px;
    gap: 8px;
  }
  .tyc-topbar-left { gap: 10px; }
  .tyc-title { font-size: 14px; }
}

@media (max-width: 480px) {
  .tyc-topbar {
    flex-direction: column;
    align-items: flex-start;
  }
  .tyc-topbar-left {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
    width: 100%;
  }
  .tyc-topbar-right {
    width: 100%;
    flex-wrap: wrap;
  }
  .tyc-segmented {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    width: 100%;
  }
  .tyc-seg-btn {
    padding: 5px 10px;
    font-size: 11px;
    white-space: normal;
  }
  .tyc-content {
    padding: 10px 8px;
  }
}
</style>
