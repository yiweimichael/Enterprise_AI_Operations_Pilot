import { NextResponse, type NextRequest } from "next/server";

// Optimistic check only: without a session cookie there is no point loading the
// chat, so go to the sign-in page. The cookie is not verified here (the backend
// holds the signing key); an expired one is caught when /api/auth/me returns 401.
export function proxy(request: NextRequest) {
  if (!request.cookies.has("session")) {
    return NextResponse.redirect(new URL("/login", request.url));
  }
  return NextResponse.next();
}

export const config = {
  matcher: ["/"],
};
