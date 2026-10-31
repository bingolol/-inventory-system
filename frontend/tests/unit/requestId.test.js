import { describe, it, expect } from 'vitest'
import { newRequestId } from '../../src/utils/requestId'

describe('newRequestId', () => {
  it('returns a non-empty unique identifier for each call', () => {
    const first = newRequestId()
    const second = newRequestId()
    expect(first).toBeTruthy()
    expect(second).toBeTruthy()
    expect(first).not.toBe(second)
  })
})
