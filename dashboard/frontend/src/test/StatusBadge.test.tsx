/**
 * #413: a run that simply completed its planned `max_iterations` (or stopped early on
 * `stall`) must not read as the same amber "budget exhausted" pill as one that hit a
 * real money/metric-call ceiling.
 */
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { StatusBadge } from '../components/StatusBadge'

describe('StatusBadge', () => {
  it('renders a neutral "plan completed" pill when status_kind is plan', () => {
    render(<StatusBadge status="budget_exhausted" reason="max_iterations reached (2/2)" kind="plan" />)
    expect(screen.getByText('plan completed')).toBeInTheDocument()
    expect(screen.queryByText('budget exhausted')).toBeNull()
  })

  it('keeps the amber "budget exhausted" pill when status_kind is cap', () => {
    render(<StatusBadge status="budget_exhausted" reason="max_usd reached ($40.00/$40.00)" kind="cap" />)
    expect(screen.getByText('budget exhausted')).toBeInTheDocument()
  })

  it('keeps the amber "budget exhausted" pill when kind is absent (old run dirs)', () => {
    render(<StatusBadge status="budget_exhausted" reason="max_usd reached ($40.00/$40.00)" />)
    expect(screen.getByText('budget exhausted')).toBeInTheDocument()
  })
})
