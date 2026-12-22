import UnifiedNavBar from '../components/UnifiedNavBar'
import Footer from '../components/shared/Footer'

// The password gate used POST /api/auth + GET /api/business-logic on Cloud Run.
// A static site cannot keep a password or a secret, so the gate is gone; the
// page stays (hidden from the nav) with a short notice until there is real
// content and a decision on whether to publish it.
export default function BusinessLogicPage() {
  return (
    <div className="min-h-screen flex flex-col">
      <UnifiedNavBar />
      <div className="flex flex-col items-center justify-center flex-1 px-6 py-16">
        <h1 className="text-[36px] font-mono font-bold mb-2">Business Logic</h1>
        <p data-testid="business-logic-unavailable" className="text-muted text-sm mb-10 text-center max-w-sm">
          This section is not available on the static version of the site.
        </p>
      </div>
      <Footer />
    </div>
  )
}
