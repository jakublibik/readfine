/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  // hover: utilities apply only on a real pointer. A tap leaves :hover on the button
  // until the next tap elsewhere, so on a phone its fill stayed lit after the press.
  // The dark overrides of these utilities in base.html carry the same media query.
  future: { hoverOnlyWhenSupported: true },
  content: [
    "./backend/app/templates/**/*.html",
    // The live landing.html is a gitignored per-instance copy; its classes must come
    // from landing.example.html, or a local build would differ from CI's.
    "!./backend/app/templates/landing.html",
    "./backend/app/static/js/**/*.js",
  ],
  theme: {
    extend: {
      keyframes: {
        'chat-bounce': {
          '0%, 100%': { transform: 'translateY(0)' },
          '50%':       { transform: 'translateY(-4px)' },
        },
        'half-turn': { to: { transform: 'rotate(180deg)' } },
      },
      animation: {
        'chat-bounce': 'chat-bounce 0.8s ease-in-out infinite',
        // For icons that look the same upside down, at the speed of animate-spin: each
        // round is half a turn, so the spin can end cleanly every half second.
        'half-turn': 'half-turn 0.5s linear infinite',
      },
    },
  },
  plugins: [
    require('@tailwindcss/typography'),
  ],
}
