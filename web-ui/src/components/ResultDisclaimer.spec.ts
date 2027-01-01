import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ResultDisclaimer from './ResultDisclaimer.vue'

describe('ResultDisclaimer', () => {
  it('shows the unified research disclaimer and manual link', () => {
    const wrapper = mount(ResultDisclaimer)

    expect(wrapper.text()).toContain('不代表未来收益')
    expect(wrapper.text()).toContain('不构成投资建议')
    expect(wrapper.get('a[href="/user-manual"]').text()).toContain('免责声明')
  })
})
