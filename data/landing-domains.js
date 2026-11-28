const isAxcalon = process.env.NEXT_PUBLIC_AXCALON_LANDING === 'true';

export const domain = isAxcalon ? 'axcalon.com' : 'naxusai.com';
export const landingHost = isAxcalon ? domain : `www.${domain}`;
