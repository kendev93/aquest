<script setup lang="ts">
/**
 * 回测 / 研究结果区的统一免责说明。
 *
 * 文案与仓库根目录 DISCLAIMER.md 和使用手册的免责声明章节保持一致；只做展示、无交互，
 * 各结果页统一放在主内容末尾，避免每个页面各写一份口径不同的提示。
 */
</script>

<template>
  <p class="result-disclaimer" data-testid="result-disclaimer">
    <strong>免责声明</strong>：以上结果均为基于本地历史数据的模拟，不代表未来收益，也不构成投资建议；历史表现不能保证未来结果。
    <a href="/user-manual">查看完整免责声明</a>
  </p>
</template>

<style scoped>
.result-disclaimer {
  margin: 22px 0 0;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-left: 2px solid var(--warning);
  background: var(--theme-panel, rgba(11, 18, 35, 0.72));
  color: var(--muted);
  font-size: 12px;
  line-height: 1.6;
}

.result-disclaimer strong {
  color: var(--warning);
  font-weight: 700;
}

.result-disclaimer a {
  margin-left: 8px;
  color: var(--accent);
  text-decoration: none;
  white-space: nowrap;
}

.result-disclaimer a:hover {
  text-decoration: underline;
}
</style>
