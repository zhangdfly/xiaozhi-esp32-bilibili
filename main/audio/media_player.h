#ifndef MEDIA_PLAYER_H_
#define MEDIA_PLAYER_H_

#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>

#include "audio_service.h"

class MediaPlayer {
public:
    using BufferedCallback = std::function<void(uint32_t playback_id)>;
    using FinishedCallback = std::function<void(uint32_t playback_id, const std::string& error)>;

    explicit MediaPlayer(AudioService& audio_service);
    ~MediaPlayer();

    bool Prepare(std::string audio_url, std::string bearer_token, uint32_t playback_id,
                 BufferedCallback buffered_callback, FinishedCallback finished_callback);
    void SetOutputEnabled(uint32_t playback_id, bool enabled);
    void Stop();
    void OnAudioOutputDrained();
    bool IsActive() const;

private:
    struct Session;
    struct WorkerContext;

    AudioService& audio_service_;
    mutable std::mutex mutex_;
    std::shared_ptr<Session> current_session_;

    static void WorkerEntry(void* arg);
    void WorkerTask(const std::shared_ptr<Session>& session);
    void CompleteSession(const std::shared_ptr<Session>& session, std::string error);
    void NotifyBuffered(const std::shared_ptr<Session>& session);
    bool DrainBufferedPackets(const std::shared_ptr<Session>& session);
    bool WaitForReadCapacity(const std::shared_ptr<Session>& session);
};

#endif  // MEDIA_PLAYER_H_
