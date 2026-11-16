export interface VideoSample {
  duration_seconds: number; size_bytes: number; width: number; height: number; has_audio: boolean | null;
}

export function readVideoSample(file: File): Promise<VideoSample> {
  // 用浏览器读取本地元数据，释放临时地址；不播放、不上传，未提供音轨信息时保持未知。
  return new Promise((resolve, reject) => {
    const video = document.createElement('video') as HTMLVideoElement & { audioTracks?: { length: number } };
    const url = URL.createObjectURL(file);
    const timer = window.setTimeout(() => finish(new Error('读取视频参数超时。')), 10000);
    function finish(error?: Error) {
      // 三种终态共用清理流程，避免大视频临时地址和定时器泄漏。
      window.clearTimeout(timer); video.onloadedmetadata = video.onerror = null;
      if (error) reject(error);
      else resolve({ duration_seconds: video.duration, size_bytes: file.size, width: video.videoWidth, height: video.videoHeight,
        has_audio: video.audioTracks ? video.audioTracks.length > 0 : null });
      video.removeAttribute('src'); video.load(); URL.revokeObjectURL(url);
    }
    video.preload = 'metadata';
    video.onloadedmetadata = () => finish(Number.isFinite(video.duration) && video.duration > 0 && video.videoWidth > 0 && video.videoHeight > 0 ? undefined : new Error('未能读取有效视频参数。'));
    video.onerror = () => finish(new Error('浏览器无法读取此文件的视频参数。'));
    video.src = url;
  });
}
