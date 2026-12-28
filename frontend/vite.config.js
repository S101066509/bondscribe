import {defineConfig,loadEnv} from 'vite';
import react from '@vitejs/plugin-react';
import {fileURLToPath} from 'node:url';
export default defineConfig(({mode})=>{const env=loadEnv(mode,fileURLToPath(new URL('../.dev',import.meta.url)),'');const target=process.env.BOND_API_URL||`http://127.0.0.1:${process.env.API_PORT||env.API_PORT||8010}`;return {root:fileURLToPath(new URL('.',import.meta.url)),plugins:[react()],build:{outDir:fileURLToPath(new URL('../.dev/build/web',import.meta.url)),emptyOutDir:true},server:{host:'127.0.0.1',port:3000,strictPort:true,proxy:{'/api':target,'/health':target}}};});
