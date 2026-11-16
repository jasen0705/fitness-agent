import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import PwaStatus from './PwaStatus';
import './styles.css';
import './engineering.css';
import './chat.css';
import './typography.css';
import './workspace.css';

ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><App/><PwaStatus/></React.StrictMode>);
